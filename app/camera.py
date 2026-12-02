import gc
import logging
import os
import threading
import time
import uuid
from collections import deque
from datetime import datetime
from pathlib import Path

from . import detectors
from .db import TZ
from .pacing import FORCE_SECONDS, SENTINEL_FORCE_SECONDS, analysis_wanted, in_window, preview_due
from .sources import local_device
from . import focus, image_auto, image_controls
from .config import CLIPS, DATA, CAMERA_FIELDS, LFM_DIR
os.environ.setdefault('YOLO_CONFIG_DIR', str(DATA / 'ultralytics'))
os.environ.setdefault('OPENCV_FFMPEG_CAPTURE_OPTIONS', 'rtsp_transport;tcp')

import cv2
import numpy as np

from .fall_verify import FallVerifier, crop_person
from .falls import FallDetector
from .overlay import annotate, draw_skeleton, draw_zones
from .pacing import DetectionPacing, MotionGate, Stillness, TouchThrottle
from .presence import Presence
from .restricted import FATHER, PhotoSchedule, RestrictedWatch
from .tracking import PersonTracker
from .recorder import Recorder, audio_url
from .recognition import Recognition

log = logging.getLogger(__name__)
# A loop pass above this is logged with its stages; so is waiting this long for a camera frame.
STALL_SECONDS = .3
STALL_WAIT_SECONDS = 1.0
EXPOSURE_WARN=.12  # Fração de pixels estourados (≥ 250) que já conta como imagem estourada (janela, sol direto).
AREA_GAP=10  # Seconds without anyone inside before the next entry counts as a new visit to that area.
REMINDER_GAP=60  # Seconds between two reminders at least.
FLOOR_COLOR=(90,160,60)  # BGR: the floor strips in front of a restricted area are green.
RESTRICTED_COLOR=(60,60,200)  # BGR: restricted areas are red, fall areas blue.
# Ultralytics initialization touches process-wide configuration; serialize warmup.
MODEL_LOAD_LOCK = threading.Lock()


def resize_width(frame, limit):
    height,width=frame.shape[:2]
    if width<=limit:
        return frame
    # Up to 2x (1080p -> 720p preview) bilinear looks the same and costs ~4x less than INTER_AREA,
    # which ran on every frame of the camera loop; larger reductions keep INTER_AREA against aliasing.
    interpolation=cv2.INTER_AREA if width>2*limit else cv2.INTER_LINEAR
    return cv2.resize(frame,(limit,round(height*limit/width)),interpolation=interpolation)


class LiveFrames:
    """Continuously drain RTSP and keep one latest frame instead of a backlog."""
    def __init__(self, capture):
        self.capture=capture
        self.condition=threading.Condition()
        self.stopping=threading.Event()
        self.frame=None
        self.timestamp=0
        self.sequence=0
        self.arrivals=deque(maxlen=90)
        self.consumed=0
        self.failed=False
        # Seconds between decoded frames (0 = all). Frames in between are only grabbed: USB cameras skip
        # the MJPEG decode, RTSP still decodes inside grab() but the rest of the pipeline sees fewer frames.
        self.interval=0
        self.thread=threading.Thread(target=self.run,daemon=True,name='rtsp-reader')
        self.thread.start()

    def run(self):
        last=0
        while not self.stopping.is_set():
            if self.interval and time.monotonic()-last<self.interval:
                if not self.capture.grab():
                    with self.condition:
                        self.failed=True
                        self.condition.notify_all()
                    return
                continue
            ok,frame=self.capture.read()
            last=time.monotonic()
            with self.condition:
                if not ok:
                    self.failed=True
                    self.condition.notify_all()
                    return
                self.frame=frame
                self.timestamp=time.time()
                self.sequence+=1
                self.arrivals.append(time.monotonic())
                self.condition.notify_all()

    def read(self):
        with self.condition:
            self.condition.wait_for(lambda:self.failed or self.sequence!=self.consumed,timeout=6)
            if self.failed or self.sequence==self.consumed:
                return False,None,0
            self.consumed=self.sequence
            # OpenCV read allocates a new array; readers never mutate this frame.
            return True,self.frame,self.timestamp

    def measured_fps(self):
        with self.condition:
            return (len(self.arrivals)-1)/(self.arrivals[-1]-self.arrivals[0]) if len(self.arrivals)>1 else 0

    def close(self):
        self.stopping.set()
        self.thread.join(timeout=7)


def current_profile(settings):
    return image_controls.controls_for(settings.image_profile,settings.image_custom,settings.image_presets)


def wanted_profile(settings, hour, ladder=None):
    """The picture profile that should be active now, by the chosen mode."""
    if settings.image_mode=='schedule':
        return image_auto.scheduled_profile([r.model_dump() for r in settings.image_schedule],hour,settings.image_profile)
    if settings.image_mode=='adaptive' and ladder is not None:
        return ladder.profile
    return settings.image_profile


class CameraWorker:
    watchers=staticmethod(lambda: 1)   # How many people are watching this camera's live picture (set by the manager); 1 = always draw it.
    image_active=None     # Picture profile applied to the USB camera by this worker (None until the first check).
    image_checked=None
    focus_probe_until=0.0    # While in the future the sharpness of the picture is measured (someone is looking at it).
    focus_scores=None        # Recent (time, sharpness) readings.
    focus_region=''
    image_hold=0.0
    image_luma=None
    image_remote_at=None
    image_clipped=0.0
    exposure_checked=None
    exposure_blown_since=None
    image_remote=False
    image_ladder=None
    open_visits=None      # Per worker once used: area index -> the visit being measured.
    on_visit_time=None    # Called with (visit id, seconds so far) while a visit to a restricted area lasts.

    def __init__(self, db, config, recognition=None, camera_id='main'):
        self.db,self.config=db,config
        self.camera_id=camera_id
        self.recognition=recognition or Recognition(db)
        self.stop_event=threading.Event()
        self.lock=threading.Lock()
        self.thread=None
        self.manual_requested=False
        self.falls=FallDetector()
        self.fall_verifier=FallVerifier(LFM_DIR,int(os.environ.get('LFM_THREADS','2')))
        self.fall_rearm=[]   # Track ids of suspected falls the model dismissed; re-armed on the next analysed frame.
        # Called with (camera_id, camera_name, jpeg bytes, seconds lying) when a fall is suspected.
        self.on_fall=None
        self.on_presence=None  # Called with (camera_id, camera_name, time) when a presence record starts.
        # Called with (camera_id, camera_name, jpeg bytes, person name) when a restricted area visit starts.
        self.on_restricted=None
        self.open_visits=None   # area index -> the visit being measured.
        self.pose_points=None   # Pose keypoints of the people in the last analysed frame (only while the hands rule is on).
        self.on_visit_time=None   # Called with (visit id, seconds so far) while a visit to a restricted area lasts.
        self.on_street=None   # Called every analysed frame of a guarded camera: (camera id, name, stranger in view, time, jpeg maker).
        self.on_visit=None   # Called with (camera id, time, name) at the start of every visit to a restricted area.
        self.on_reminder=None   # Called with (camera id, text) when the father goes into a restricted area (a sound on the kitchen screen).
        self.last_reminder=0.0
        self.area_seen={}   # Area index -> last moment someone was inside (a new visit starts after AREA_GAP seconds without anyone).
        self.restricted=RestrictedWatch()
        self.photos=PhotoSchedule()
        self.last_stall_log=0
        self.jpeg=None
        self.zones_until=0  # Botão do totem: até este instante, desenha as áreas restritas no quadro mesmo com o modo desligado.
        self.sequence=0
        self.status={'state':'paused','people':0,'last_frame':None,'event_id':None,'error':None,
                     'inference_ms':None,'detection_fps':0,'fps':0,'frame_age_ms':None,'sentinel':False,'detector':None,'device':None,'gpu':None,'half':False,
                     'analysis_active':False,'manual_recording':False,'manual_requested':False,'manual_event_id':None,
                     'source_width':None,'source_height':None,'source_fps':None,'input_fps':None,'tracks':[],
                     'restricted_recording':False}

    def update(self, **values):
        with self.lock:
            self.status.update(values)

    def snapshot(self):
        with self.lock:
            result=self.status.copy()
        if result['state']=='online' and result['last_frame'] and time.time()-result['last_frame']>5:
            result.update(state='offline',error='Câmera sem imagens recentes.',people=0,tracks=[])
        return result

    def request_recording(self, enabled):
        with self.lock:
            if enabled and (self.status['state']!='online' or not self.status['last_frame'] or time.time()-self.status['last_frame']>5):
                raise ValueError('Inicie a câmera e aguarde a imagem para gravar.')
            self.manual_requested=enabled
            self.status['manual_requested']=enabled
        return {'requested':enabled}

    def report_stall(self, lap, recording):
        """Log where the time went when one loop pass is slow (at most every 5 s)."""
        waited,work=lap[1]-lap[0],lap[-1]-lap[1]
        if (work<STALL_SECONDS and waited<STALL_WAIT_SECONDS) or time.monotonic()-self.last_stall_log<5:
            return
        self.last_stall_log=time.monotonic()
        stages=('controle','detecção','desenho/gravação','prévia')
        detail=', '.join(f'{name} {(end-begin)*1000:.0f} ms' for name,begin,end in zip(stages,lap[1:],lap[2:]))
        log.warning('Câmera %s: volta lenta de %.0f ms (espera por quadro %.0f ms; %s)%s',
                    self.camera_id,work*1000,waited*1000,detail,' durante gravação' if recording else '')

    @staticmethod
    def pose_of(result, tracker):
        """The pose keypoints of each tracked person, in the order of the boxes (None where the model gave none)."""
        if result.keypoints is None:
            return []
        points=result.keypoints.data.cpu().numpy()
        return [points[i] if i<len(points) else None for i in tracker.last_indices]

    def check_falls(self, result, tracker, boxes, ids, frame, now, settings):
        """Update lying durations from pose keypoints and report new suspected falls."""
        if not settings.fall_detection_enabled or result.keypoints is None:
            self.falls.reset()
            return {}
        points=result.keypoints.data.cpu().numpy()
        keypoints=[points[i] if i<len(points) else None for i in tracker.last_indices]
        height,width=frame.shape[:2]
        while self.fall_rearm:
            self.falls.rearm(self.fall_rearm.pop(),now)
        lying,falls=self.falls.update(now,boxes,ids,keypoints,(width,height),settings.fall_zones,settings.fall_seconds)
        if falls and self.on_fall:
            snapshot=annotate(frame,boxes,ids,{},lying)
            encoded,jpeg=cv2.imencode('.jpg',resize_width(snapshot,1280),[cv2.IMWRITE_JPEG_QUALITY,85])
            if encoded:
                seconds=max(lying[k] for k in falls)
                crops=None
                if settings.fall_verify_enabled and self.fall_verifier.available():
                    by_id=dict(zip(ids,boxes))
                    crops=[crop_person(frame,by_id[k]) if k in by_id else None for k in falls]
                if crops:
                    # The model takes seconds on a slow CPU: never hold up the detection loop.
                    threading.Thread(target=self.verify_fall,args=(list(falls),crops,settings.camera_name,jpeg.tobytes(),seconds),daemon=True,name=f'fall-verify-{self.camera_id}').start()
                else:
                    self.report_fall(settings.camera_name,jpeg.tobytes(),seconds)
        return lying

    def report_fall(self, camera_name, jpeg, seconds):
        try:
            self.on_fall(self.camera_id,camera_name,jpeg,seconds)
        except Exception:
            log.exception('Falha ao registrar possível queda')

    def verify_fall(self, keys, crops, camera_name, jpeg, seconds):
        """Drop the alert only when every flagged box was clearly judged "not lying down"; otherwise send it as usual."""
        answers=[self.fall_verifier.is_lying(crop) if crop else None for crop in crops]
        if answers and all(answer is False for answer in answers):
            log.warning('Câmera %s: possível queda descartada, o modelo viu que não há pessoa deitada no recorte (caixas %s). Nova checagem após o tempo configurado.',
                        self.camera_id,keys)
            self.fall_rearm.append(keys)
            return
        self.report_fall(camera_name,jpeg,seconds)

    def log_visits(self, now, settings, person, kind='unknown', snapshot=None):
        """One visit per area each time someone goes in after it was empty, so a report can say how often the fridge or the cupboard was opened.

        `snapshot` makes the picture of the moment (only called for a new visit); the visit's length is kept up to date while it lasts.
        """
        names=settings.restricted_zone_names
        if self.open_visits is None:
            self.open_visits={}
        for index in self.restricted.areas:
            if now-self.area_seen.get(index,-AREA_GAP)>=AREA_GAP and self.on_visit:
                name=(names[index] if index<len(names) else '') or (f'Área {index+1}' if len(settings.restricted_zones)>1 else 'Área restrita')
                try:
                    visit=self.on_visit(self.camera_id,now,name,person,kind,snapshot)
                    self.open_visits[index]={'id':visit,'start':now,'written':now} if visit else None
                    if not visit:
                        self.open_visits.pop(index,None)
                except Exception:
                    log.exception('Falha ao registrar ida à área restrita')
            current=self.open_visits.get(index)
            if current and self.on_visit_time and now-current['written']>=2:
                current['written']=now
                try:
                    self.on_visit_time(current['id'],now-current['start'])
                except Exception:
                    log.exception('Falha ao medir a ida à área restrita')
            self.area_seen[index]=now

    def measure_focus(self, frame, boxes, now):
        """Sharpness of the person (or the middle of the picture), a few times a second, only while somebody is looking at it."""
        if self.focus_scores is None:
            self.focus_scores=deque(maxlen=60)
        if self.focus_scores and now-self.focus_scores[-1][0]<.12:
            return
        found=focus.region_sharpness(frame,boxes)
        if found:
            self.focus_scores.append((now,found[0]))
            self.focus_region=found[1]

    def measure_exposure(self, frame, now):
        """A cada poucos segundos: brilho médio e fração de pixels estourados (≥ 250), para qualquer câmera (alimenta o aviso de Saúde)."""
        if self.exposure_checked is not None and now-self.exposure_checked<5:
            return
        self.exposure_checked=now
        gray=cv2.cvtColor(frame,cv2.COLOR_BGR2GRAY)
        level=float(cv2.resize(gray,(32,18),interpolation=cv2.INTER_AREA).mean())
        self.image_luma=level if self.image_luma is None else self.image_luma*.7+level*.3
        self.image_clipped=float((cv2.resize(gray,(160,90),interpolation=cv2.INTER_AREA)>=250).mean())
        if self.image_clipped>=EXPOSURE_WARN:
            self.exposure_blown_since=self.exposure_blown_since or now
        else:
            self.exposure_blown_since=None
        self.update(image_luma=round(self.image_luma),image_clipped=round(self.image_clipped,3),image_blown=bool(self.exposure_blown_since and now-self.exposure_blown_since>=120))

    def image_target_checked(self, settings, now):
        """Câmera no totem (RTSP): há alvo remoto? Reavalia a cada minuto (o resultado muda só ao parear)."""
        if self.image_remote_at is None or now-self.image_remote_at>60:
            self.image_remote_at=now
            self.image_remote=isinstance(image_controls.target_for(settings),image_controls.Remote)
        return self.image_remote

    def manage_image(self, frame, now, settings, source):
        """USB camera picture profile: apply the one the mode asks for (by the hour, or by the brightness); checked every few seconds."""
        if self.image_checked is not None and now-self.image_checked<5:
            return
        if time.time()<self.image_hold:
            return   # Someone is trying a profile by hand: leave the picture alone for a while.
        self.image_checked=now
        if settings.image_mode=='fixed' and self.image_active==settings.image_profile:
            return
        if source is None:
            return
        level=self.image_luma if self.image_luma is not None else float(cv2.resize(cv2.cvtColor(frame,cv2.COLOR_BGR2GRAY),(32,18),interpolation=cv2.INTER_AREA).mean())
        if self.image_ladder is None or self.image_ladder.profiles!=list(settings.image_ladder):
            self.image_ladder=image_auto.Ladder(settings.image_ladder,start=self.image_active)
        if settings.image_mode=='adaptive':
            self.image_ladder.update(self.image_luma,now,self.image_clipped)
        profile=wanted_profile(settings,datetime.now(TZ).hour,self.image_ladder)
        if profile!=self.image_active:
            try:
                image_controls.apply(source,image_controls.controls_for(profile,settings.image_custom,settings.image_presets))
                log.info('Perfil de imagem da câmera %s: %s (brilho %.0f)',self.camera_id,profile,self.image_luma)
            except Exception:
                log.exception('Falha ao aplicar o perfil de imagem da câmera')
            self.image_active=profile
        self.update(image_active=self.image_active)

    def check_street(self, boxes, ids, labels, frame, now, settings):
        """Street mode: tell the application whether someone nobody recognised is in view."""
        stranger=any(key is not None and (not labels.get(str(key),{}).get('person_id') or labels[str(key)].get('expected') is False) for key in ids)   # A prestador outside the allowed hours counts as a stranger.
        def jpeg():
            encoded,data=cv2.imencode('.jpg',resize_width(draw_zones(annotate(frame,boxes,ids,labels),[],RESTRICTED_COLOR),1280),[cv2.IMWRITE_JPEG_QUALITY,85])
            return data.tobytes() if encoded else None
        try:
            self.on_street(self.camera_id,settings.camera_name,stranger,now,jpeg)
        except Exception:
            log.exception('Falha ao avaliar o Modo rua')

    def check_restricted(self, zone, boxes, ids, labels, frame, now, settings):
        """Update the restricted area visit; alert once when it starts, if enabled."""
        height,width=frame.shape[:2]
        inside=self.restricted.update(boxes,ids,labels,(width,height),settings.restricted_zones,settings.restricted_who,now,settings.restricted_min_seconds,settings.restricted_still,self.pose_points if settings.restricted_hands else None,settings.restricted_floor)
        started=zone.update(now,len(inside))=='start'
        if any(key in self.restricted.watched for key in inside):
            kind='father'
        elif any(label.get('person_id') and not label.get('monitored') and label['person_id']!=FATHER and label.get('relation','family')=='family' for label in labels.values()):
            kind='family'   # Someone registered who is not monitored is in view: probably them at the fridge.
        else:
            kind='unknown'
        def snapshot():
            encoded,data=cv2.imencode('.jpg',resize_width(draw_zones(annotate(frame,boxes,ids,labels),settings.restricted_zones,RESTRICTED_COLOR),960),[cv2.IMWRITE_JPEG_QUALITY,80])
            return data.tobytes() if encoded else None
        self.log_visits(now,settings,next((labels.get(str(k),{}).get('name') for k in inside if labels.get(str(k),{}).get('name')),None),kind,snapshot)
        if started and settings.restricted_pause_with_family and any(
                label.get('person_id') and not label.get('monitored') and label['person_id']!=FATHER and label.get('relation','family')=='family' for label in labels.values()):
            return   # Family is with him: the visit is still counted, but nobody needs a warning.
        if started and settings.restricted_reminder and self.on_reminder and now-self.last_reminder>=REMINDER_GAP \
                and any(key in self.restricted.watched for key in inside):
            self.last_reminder=now
            try:
                self.on_reminder(self.camera_id,settings.restricted_reminder_text)
            except Exception:
                log.exception('Falha ao lembrar o pai na área restrita')
        if not started or not (settings.restricted_alert or settings.restricted_alert_always) or not self.on_restricted:
            return
        name=next((labels.get(str(k),{}).get('name') for k in inside if labels.get(str(k),{}).get('name')),None)
        snapshot=draw_zones(annotate(frame,boxes,ids,labels),settings.restricted_zones,RESTRICTED_COLOR)
        encoded,jpeg=cv2.imencode('.jpg',resize_width(snapshot,1280),[cv2.IMWRITE_JPEG_QUALITY,85])
        if encoded:
            try:
                self.on_restricted(self.camera_id,settings.camera_name,jpeg.tobytes(),name,None,settings.restricted_whatsapp)
            except Exception:
                log.exception('Falha ao registrar visita à área restrita')

    def keep_photo(self, event_id, frame, now, ids, labels):
        """Restricted mode: a few photos show who was there in a record without video."""
        # Someone recognized is news; unrecognized people count as one, so tracker churn spends no photos.
        people={labels.get(str(k),{}).get('name') or '?' for k in ids}
        if not self.photos.due(event_id,now,people):
            return
        try:
            encoded,jpeg=cv2.imencode('.jpg',resize_width(frame,1280),[cv2.IMWRITE_JPEG_QUALITY,80])
            if encoded:
                photo_id=uuid.uuid4().hex
                (CLIPS/f'{photo_id}.jpg').write_bytes(jpeg.tobytes())
                self.db.add_photo(photo_id,event_id,now)
        except Exception:
            log.exception('Falha ao guardar foto do registro')

    def start(self):
        self.thread=threading.Thread(target=self.run,daemon=True,name=f'camera-{self.camera_id}')
        self.thread.start()

    def stop(self):
        self.stop_event.set()
        if self.thread:
            self.thread.join(timeout=20)
        self.recognition.stop()

    def run(self):
        model=None
        tracker=None
        model_options=None
        result=None
        def release_model():
            nonlocal model,model_options,result,tracker
            self.recognition.stop()
            self.recognition.reset_tracks()
            result=None;model=None;model_options=None;tracker=None
            gc.collect()
            import sys
            torch=sys.modules.get('torch')
            if torch is not None and torch.cuda.is_initialized():torch.cuda.empty_cache()
            self.update(sentinel=False,detector=None,device=None,gpu=None,half=False,analysis_active=False)
        cv2.setNumThreads(2)
        while not self.stop_event.is_set():
            settings=self.config.get()
            if not settings.enabled or not settings.analysis_enabled:
                if model is not None or (self.recognition.thread and self.recognition.thread.is_alive()):
                    release_model()
            if not settings.enabled:
                self.update(state='paused',people=0,event_id=None,error=None,fps=0,tracks=[])
                self.stop_event.wait(.3)
                continue
            cap=live=None
            recorder=Recorder(self.db)
            manual_recorder=Recorder(self.db)
            manual_event=None
            analysis_active=None
            event_id=None
            latest_time=time.time()
            reason='stopped'
            tracker=None
            presence=Presence(settings.min_presence_seconds,settings.absence_seconds)
            # A restricted area visit, timed like presence; in restricted mode it gates recording.
            zone=Presence(settings.min_presence_seconds,settings.absence_seconds)
            preroll=deque()   # (JPEG, time) of the last seconds while someone is in view but nothing is being recorded (restricted mode).
            visit_hold=False  # The area was entered during this presence: keep recording until the person is gone.
            self.restricted.reset()
            self.recognition.reset_tracks()
            last_recognition=0
            touch=TouchThrottle()
            pacing=DetectionPacing()
            stillness=Stillness()
            gate=MotionGate()
            rates=deque(maxlen=90)
            try:
                self.update(state='connecting',error=None,people=0)
                source=settings.camera_source
                local=local_device(source)
                is_file=local is None and '://' not in source
                if local:
                    device,(width,height,rate)=local
                    # MJPEG keeps 1080p30 within what a USB 2 camera can send.
                    cap=cv2.VideoCapture(device,cv2.CAP_V4L2)
                    cap.set(cv2.CAP_PROP_FOURCC,cv2.VideoWriter_fourcc(*'MJPG'))
                    cap.set(cv2.CAP_PROP_FRAME_WIDTH,width);cap.set(cv2.CAP_PROP_FRAME_HEIGHT,height);cap.set(cv2.CAP_PROP_FPS,rate)
                else:
                    cap=cv2.VideoCapture(source,cv2.CAP_FFMPEG,[cv2.CAP_PROP_OPEN_TIMEOUT_MSEC,5000,cv2.CAP_PROP_READ_TIMEOUT_MSEC,5000])
                if not cap.isOpened():
                    raise RuntimeError('Não foi possível abrir a câmera USB. Ela pode estar ausente ou em uso por outro programa (como o MediaMTX).' if local
                                       else 'Não foi possível abrir a câmera. Confira endereço, rede e transmissão.')
                cap.set(cv2.CAP_PROP_BUFFERSIZE,1)
                self.image_active=self.image_checked=None   # A freshly opened camera gets its profile applied again.
                source_fps=cap.get(cv2.CAP_PROP_FPS)
                if not np.isfinite(source_fps) or source_fps<1 or source_fps>120:
                    source_fps=30
                self.update(source_width=int(cap.get(cv2.CAP_PROP_FRAME_WIDTH)),source_height=int(cap.get(cv2.CAP_PROP_FRAME_HEIGHT)),source_fps=round(source_fps,1))
                next_frame=next_detection=0
                last_preview=None
                detected_boxes=[];detected_ids=[];last_inference_ms=None;detected_lying={}
                detections=deque(maxlen=90)
                sentinel_on=False
                file_start=time.time()
                file_frames=0
                if not is_file:
                    live=LiveFrames(cap)
                while not self.stop_event.is_set():
                    current=self.config.get()
                    restart=('camera_source','fps','confidence','min_presence_seconds','absence_seconds','segment_seconds','recognition_enabled','device','detection_size','detection_fps','recording_width','camera_name','track_hold_seconds')
                    if not current.enabled or any(getattr(current,k)!=getattr(settings,k) for k in restart):
                        reason='settings_changed'
                        break
                    # Watch mode keeps the analysis armed during its hours even when it was paused by hand.
                    night=current.sentinel_enabled and (current.sentinel_always or in_window(datetime.now(TZ).hour,current.sentinel_start_hour,current.sentinel_end_hour))
                    sentinel=bool(live and analysis_active and night and event_id is None and manual_event is None
                        and not presence.active and presence.candidate is None and not detected_boxes and pacing.idle(time.time()))
                    if sentinel!=sentinel_on:
                        sentinel_on=sentinel
                        if live:live.interval=1/current.sentinel_fps if sentinel else 0
                        gate.force_seconds=SENTINEL_FORCE_SECONDS if sentinel else FORCE_SECONDS
                        self.update(sentinel=sentinel)
                    lap_start=time.perf_counter()
                    if live:
                        ok,original,now=live.read()
                    else:
                        ok,original=cap.read()
                        due=file_start+file_frames/source_fps
                        file_frames+=1
                        self.stop_event.wait(max(0,due-time.time()))
                        now=time.time()
                    if not ok:
                        if is_file:
                            reason='file_ended'
                            current.enabled=False
                            self.config.save(current)
                            break
                        raise RuntimeError('A câmera parou de enviar imagens. Tentando reconectar.')
                    if now<next_frame:
                        continue
                    # Tolerance avoids accidentally reducing a 30 fps source to 15 fps.
                    next_frame=now+1/settings.fps-.003
                    lap=[lap_start,time.perf_counter()]  # Stage times, logged when the loop stalls.
                    wanted=analysis_wanted(current,datetime.now(TZ).hour)
                    if analysis_active != wanted:
                        if event_id is not None:
                            recorder.finish(latest_time)
                            self.db.end_event(event_id,latest_time,'analysis_paused')
                            event_id=None
                        presence=Presence(settings.min_presence_seconds,settings.absence_seconds)
                        self.recognition.stop()
                        self.recognition.reset_tracks()
                        if not wanted:
                            release_model()
                        tracker=None
                        detected_boxes=[];detected_ids=[];last_inference_ms=None;detected_lying={}
                        detections.clear();next_detection=0;gate.reset();stillness.reset()
                        self.falls.reset()
                        zone=Presence(settings.min_presence_seconds,settings.absence_seconds)
                        self.restricted.reset()
                        analysis_active=wanted
                        self.update(analysis_active=analysis_active)
                    with self.lock:
                        manual_wanted=self.manual_requested
                    if manual_wanted and manual_event is None:
                        if event_id is not None:
                            recorder.finish(latest_time)
                            self.db.end_event(event_id,latest_time,'manual_started')
                            event_id=None
                        presence=Presence(settings.min_presence_seconds,settings.absence_seconds)
                        manual_event=self.db.start_event(now,0,'manual',self.camera_id,settings.camera_name,
                            settings.model_dump(include=CAMERA_FIELDS-{'camera_source'}))
                        touch.reset()
                    elif not manual_wanted and manual_event is not None:
                        manual_recorder.finish(latest_time)
                        self.db.end_event(manual_event,latest_time,'manual_stopped')
                        manual_event=None
                        presence=Presence(settings.min_presence_seconds,settings.absence_seconds)
                    lap.append(time.perf_counter())
                    boxes=[];ids=[];labels={};count=0;inference_ms=None;action=None
                    lying={}
                    if (analysis_active and now>=next_detection and current.motion_gate and model is not None
                            and event_id is None and manual_event is None and not presence.active and presence.candidate is None
                            and not detected_boxes and pacing.idle(now) and gate.skip(original,now)):
                        # Empty and motionless: the model stays idle until something moves.
                        next_detection=now+1/pacing.fps(current,False,now)-.003
                    if analysis_active and now>=next_detection:
                        setup_started=time.time()
                        import torch
                        want_cuda=settings.device!='cpu' and torch.cuda.is_available()
                        if settings.device=='cuda' and not want_cuda:
                            raise RuntimeError('CUDA solicitado, mas a GPU não está acessível. Verifique o driver ou selecione Auto.')
                        pose=current.fall_detection_enabled or current.show_skeleton or ((current.restricted_enabled or current.restricted_alert_always) and current.restricted_hands)
                        weights,task,engine,detector_ready=detectors.resolve(current.detector_model,current.detector_engine,pose,settings.detection_size)
                        # ONNX/OpenVINO run on the CPU; only the PyTorch engine uses CUDA.
                        cuda=want_cuda and engine=='pytorch'
                        device=0 if cuda else 'cpu'
                        half=cuda
                        torch.set_num_threads(2)
                        if cuda:
                            torch.backends.cudnn.benchmark=True
                        options=(device,half,settings.detection_size,weights)
                        if model is None or model_options!=options:
                            load_started=setup_started
                            if not Path(weights).exists():
                                raise RuntimeError('Modelo YOLO não encontrado. Verifique YOLO_MODEL/POSE_MODEL ou execute scripts/download_models.py.')
                            with MODEL_LOAD_LOCK:
                                from ultralytics import YOLO
                                model=YOLO(weights,task=task)
                                self.falls.reset()
                                if model.names.get(0)!='person':
                                    raise RuntimeError('O modelo precisa detectar a classe person (0).')
                                # Warm up at the actual inference shape before opening the video.
                                model.predict(np.zeros((settings.detection_size,settings.detection_size,3),dtype=np.uint8),
                                              device=device,quantize=16 if half else 32,imgsz=settings.detection_size,verbose=False)
                            model_options=options
                            tracker=None
                            if is_file:
                                # Loading a model must not consume the beginning of a
                                # file as if playback had already advanced during warmup.
                                loading=time.time()-load_started
                                file_start+=loading
                                now+=loading
                                next_frame=now+1/settings.fps-.003
                            else:
                                # RTSP reader kept draining: use its latest frame next.
                                continue
                        self.update(detector=detectors.label(current.detector_model,current.detector_engine) if detector_ready else 'preparando',device='cuda:0' if cuda else 'cpu',gpu=torch.cuda.get_device_name(0) if cuda else None,half=cuda and bool(model.predictor.model.fp16))
                        if settings.recognition_enabled:
                            self.recognition.start()
                        begin=time.perf_counter()
                        if tracker is not None and tracker.requested!=settings.tracker_appearance_enabled:
                            tracker=None
                            self.recognition.reset_tracks()   # New numbers: the old ones must not carry names over to strangers.
                        if tracker is None:
                            tracker=PersonTracker(settings.confidence,settings.track_hold_seconds,appearance=settings.tracker_appearance_enabled)
                        result=model.predict(original,classes=[0],conf=tracker.low_confidence,imgsz=settings.detection_size,
                            device=device,quantize=16 if half else 32,max_det=20,verbose=False)[0]
                        boxes,ids=tracker.update(result.boxes,original,now)
                        detected_lying=self.check_falls(result,tracker,boxes,ids,original,now,current)
                        self.pose_points=self.pose_of(result,tracker) if pose else None
                        count=len(boxes)
                        inference_ms=round((time.perf_counter()-begin)*1000,1)
                        result=None
                        detected_boxes,detected_ids=boxes,ids
                        last_inference_ms=inference_ms
                        # Nobody moving, nobody lying, nobody at a restricted area: the analysis can take it easy until something changes.
                        calm=stillness.calm(boxes,ids,now) and not detected_lying and not self.restricted.areas
                        next_detection=now+1/pacing.fps(current,count>0 or event_id is not None or manual_event is not None,now,calm)-.003
                        detections.append(time.perf_counter())
                        if manual_event is None:
                            action=presence.update(now,count)
                            if action=='start':
                                event_id=self.db.start_event(now,count,camera_id=self.camera_id,camera_name=settings.camera_name,
                                    camera_settings=settings.model_dump(include=CAMERA_FIELDS-{'camera_source'}))
                                touch.reset()
                                if self.on_presence:
                                    try:
                                        self.on_presence(self.camera_id,settings.camera_name,now)
                                    except Exception:
                                        log.exception('Falha ao avisar sobre a presença')
                            if event_id is not None and count and touch.due(now,count):
                                self.db.touch_event(event_id,now,count)
                        if current.recognition_enabled and now-last_recognition>=self.recognition.interval(ids,now):
                            last_recognition=now
                            self.recognition.submit(event_id,original,boxes,ids,now,current)
                        labels=self.recognition.labels(ids,boxes,now,current.face_hold_seconds,sticky_seconds=current.identity_sticky_seconds if current.identity_sticky_enabled else 0,reattach_seconds=current.identity_reattach_seconds,body_threshold=current.body_threshold,camera_id=self.camera_id) if current.recognition_enabled else {}
                        if current.street_guard and self.on_street:
                            self.check_street(boxes,ids,labels,original,now,current)
                        if current.restricted_enabled or current.restricted_alert_always:
                            self.check_restricted(zone,boxes,ids,labels,original,now,current)
                        elif zone.active or zone.candidate is not None:
                            zone=Presence(settings.min_presence_seconds,settings.absence_seconds)
                    lap.append(time.perf_counter())
                    if analysis_active:
                        lying=detected_lying
                        boxes,ids=detected_boxes,detected_ids
                        count=len(boxes)
                        inference_ms=last_inference_ms
                        labels=self.recognition.labels(ids,boxes,now,current.face_hold_seconds,sticky_seconds=current.identity_sticky_seconds if current.identity_sticky_enabled else 0,reattach_seconds=current.identity_reattach_seconds,body_threshold=current.body_threshold,camera_id=self.camera_id) if current.recognition_enabled else {}
                    latest_time=now
                    if time.time()<self.focus_probe_until:
                        self.measure_focus(original,detected_boxes,time.time())
                    self.measure_exposure(original,now)
                    if (current.image_mode!='fixed' or current.image_profile!='keep') and (local or self.image_target_checked(current,now)):
                        self.manage_image(original,now,current,image_controls.target_for(current) if not local else source)
                    annotated=annotate(original,boxes,ids,labels,lying) if analysis_active else original
                    if event_id is not None:
                        if current.restricted_enabled and zone.active:
                            visit_hold=current.restricted_until_exit
                        if current.restricted_enabled and not zone.active and not visit_hold:
                            recorder.finish(now)  # Restricted mode: the record goes on, without video.
                            self.keep_photo(event_id,annotated,now,ids,labels)
                            if current.restricted_preroll_seconds>0:
                                # A short rolling buffer, so the video of a visit also shows the way to the area.
                                encoded,jpeg=cv2.imencode('.jpg',resize_width(annotated,settings.recording_width),[cv2.IMWRITE_JPEG_QUALITY,75])
                                if encoded:
                                    preroll.append((jpeg.tobytes(),now))
                                while preroll and now-preroll[0][1]>current.restricted_preroll_seconds:
                                    preroll.popleft()
                        elif recorder.writer is None:
                            recorder.audio_url=audio_url(settings.camera_source) if current.record_audio else None
                            recorder.start(event_id,resize_width(annotated,settings.recording_width),now,settings.fps,tuple(preroll))
                            preroll.clear()
                        else:
                            recorder.write(resize_width(annotated,settings.recording_width),now)
                        if action=='end':
                            recorder.finish(now)
                            self.db.end_event(event_id,now,'absence')
                            event_id=None
                        elif now-recorder.start_time>=settings.segment_seconds:
                            recorder.finish(now)
                    if event_id is None:
                        preroll.clear();visit_hold=False
                    if manual_event is not None:
                        recorded=resize_width(original,settings.recording_width)
                        if manual_recorder.writer is None:
                            manual_recorder.audio_url=audio_url(settings.camera_source) if current.record_audio else None
                            manual_recorder.start(manual_event,recorded,now,settings.fps)
                        else:
                            manual_recorder.write(recorded,now)
                        if now-manual_recorder.start_time>=settings.segment_seconds:
                            manual_recorder.finish(now)
                        if touch.due(now,count):
                            self.db.touch_event(manual_event,now,count)
                    lap.append(time.perf_counter())
                    if preview_due(self.watchers()>0 or time.time()<self.zones_until,last_preview,now):
                        last_preview=now
                        preview=resize_width(annotated,current.preview_width)
                        if analysis_active and current.show_skeleton and self.pose_points:
                            preview=draw_skeleton(preview,self.pose_points,preview.shape[1]/max(1,original.shape[1]))
                        if analysis_active and current.fall_detection_enabled:
                            preview=draw_zones(preview,current.fall_zones)
                        if (analysis_active and (current.restricted_enabled or current.restricted_alert_always)) or time.time()<self.zones_until:
                            preview=draw_zones(draw_zones(preview,current.restricted_floor,FLOOR_COLOR),current.restricted_zones,RESTRICTED_COLOR)
                        encoded,jpeg=cv2.imencode('.jpg',preview,[cv2.IMWRITE_JPEG_QUALITY,78])
                        if encoded:
                            with self.lock:
                                self.jpeg=jpeg.tobytes()
                                self.sequence+=1
                    lap.append(time.perf_counter())
                    self.report_stall(lap,event_id is not None)
                    rates.append(time.perf_counter())
                    fps=(len(rates)-1)/(rates[-1]-rates[0]) if len(rates)>1 else 0
                    tracks=[{'id':key,'name':labels.get(str(key),{}).get('name'),'person_id':labels.get(str(key),{}).get('person_id'),'monitored':bool(labels.get(str(key),{}).get('monitored')),'relation':labels.get(str(key),{}).get('relation','family'),'expected':labels.get(str(key),{}).get('expected',True),'lying_seconds':round(lying[key]) if key in lying else None,
                             'held':labels.get(str(key),{}).get('held',False),
                             'source':labels.get(str(key),{}).get('source')} for key in ids]
                    self.update(state='online',error=None,people=count,last_frame=now,event_id=event_id,
                        input_fps=round(live.measured_fps(),1) if live else source_fps,
                        manual_event_id=manual_event,manual_recording=manual_event is not None,
                        inference_ms=inference_ms,tracker=tracker.cost() if tracker is not None else None,detection_fps=round((len(detections)-1)/(detections[-1]-detections[0]),1) if len(detections)>1 else 0,fps=round(fps,1),frame_age_ms=round((time.time()-now)*1000,1),tracks=tracks,
                        restricted_recording=bool(current.restricted_enabled and (zone.active or visit_hold) and event_id is not None))
            except Exception as exc:
                reason='camera_error'
                message=str(exc) if isinstance(exc,RuntimeError) else f'Falha na captura/detecção ({type(exc).__name__}). Confira os requisitos e a câmera.'
                self.update(state='offline',error=message,people=0,event_id=None,tracks=[])
                log.exception('Camera worker: %s',message)
            finally:
                if live is not None:
                    live.close()
                if cap is not None:
                    cap.release()
                manual_recorder.finish(latest_time)
                if manual_event is not None:
                    self.db.end_event(manual_event,latest_time,reason)
                with self.lock:
                    self.manual_requested=False
                self.update(manual_recording=False,manual_requested=False,manual_event_id=None)
                recorder.finish(latest_time)
                if event_id is not None:
                    self.db.end_event(event_id,latest_time,reason)
                with self.lock:
                    self.jpeg=None
                self.recognition.reset_tracks()
                self.update(event_id=None,people=0,tracks=[])
            if reason=='camera_error':
                self.stop_event.wait(5)

        release_model()
