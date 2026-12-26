"""Thread-safe, session-local processing telemetry. No Tk or durable queue changes."""
from collections import deque
from pathlib import Path
from threading import RLock
from time import monotonic
import math
import shutil
import re

STAGES = {"download": "Скачивание и проверка видео", "convert": "Создание и проверка MP3",
          "merge": "Объединение аудио", "split": "Разбивка на части", "publish": "Проверка и сохранение результата"}
ROW_EVENTS = {"waiting":"Ожидание", "starting":"Подготовка загрузки", "downloading":"Скачивание",
              "checking":"Проверка видео", "video":"MP4 готов", "audio":"Подготовка MP3",
              "audio_source":"Звук скачан", "mp3":"MP3 готов", "done":"MP4 и MP3 готовы", "skipped":"Пропущено: уже скачано", "failed":"Ошибка загрузки",
              "audio_error":"Ошибка MP3", "audio_missing":"Нет аудиодорожки", "problematic":"Проблемная загрузка",
              "cancelled":"Остановлено", "unfinished":"Не завершено", "deferred":"Отложено для повторной попытки"}

def file_size(path):
    try:
        return Path(path).stat().st_size
    except (OSError, TypeError, ValueError):
        return None

class ProcessingLedger:
    def __init__(self):
        self.mode="both"
        self.lock=RLock()
        self.stages={}
        self.files={}
        self.outputs={}
        self.sources={}
        self.operation_data=None
        self.active=None
        self.started=monotonic()
        self.ended=None
        self.outcome=None
        self.directory=None
        self.free=None
        self.disk_at=None
        self.merge_inputs=None
        self.batch_events=deque(maxlen=80)

    def configure(self, downloads, merge, split, *, retry=False, directory=None, mode="both"):
        with self.lock:
            self.directory=Path(directory) if directory else None
            self.mode = mode
            keys=(["download"] if not retry and downloads else [])+([] if mode=="video" else ["convert"])
            if merge and not retry and mode!="video":
                keys += ["merge"] + (["split"] if split else []) + ["publish"]
            self.stages={key:{"state":"waiting","total":downloads if key=="download" else 0,
                              "done":0,"errors":0,"start":None,"end":None,"peak":0.0,"completed_at":None} for key in keys}
            self.started=monotonic()

    def disk(self):
        with self.lock:
            directory=self.directory
            now=monotonic()
            if directory is None or (self.disk_at is not None and now-self.disk_at<10):
                return
            self.disk_at=now
        try:
            free=shutil.disk_usage(directory).free
        except OSError:
            free=None
        with self.lock:
            self.free=free

    def begin(self,key,total=1):
        with self.lock:
            stage=self.stages.get(key)
            if stage is None or self.outcome is not None:
                return
            if stage["state"]!="active":
                stage.update(state="active",start=monotonic(),total=max(0,total),done=0,errors=0,peak=0.0,completed_at=None)
                self.batch_events.append((STAGES[key],"Начато",monotonic()-self.started))
            self.active=key

    def set_total(self,key,total):
        with self.lock:
            stage=self.stages.get(key)
            if stage and stage["state"]=="active":
                stage["total"]=max(0,total)

    def advance(self,key,done,errors=0):
        with self.lock:
            stage=self.stages.get(key)
            if stage and stage["state"]=="active":
                done=max(0,min(stage["total"],done))
                if done>stage["done"]:
                    stage["completed_at"]=monotonic()
                stage.update(done=done,errors=max(0,errors))
                if stage["total"]:
                    stage["peak"]=max(stage["peak"],done/stage["total"])

    def start_download(self,total, *, restored_urls=()):
        self.disk()
        self.begin("download",total)
        for url in restored_urls:
            self.download_done("skipped", url)

    def restored_merge(self,directory,batch,count):
        for key in ("merge","split","publish"):
            self.end(key)
        receipt=(batch or {}).get("merge_receipt",{})
        self.publication([directory / "Разбивка аудио" / item[2][0]
                          for item in receipt.get("outputs",[])],count)

    def skip_merge(self):
        for key in ("merge","split","publish"):
            self.end(key,"skipped")

    def download_done(self, status, url):
        with self.lock:
            stage=self.stages.get("download")
            if not stage or stage["state"]!="active":
                return
            item=self.files.setdefault(url,{"events":deque(maxlen=80),"attempts":0})
            if item.get("download_counted") and item.get("download_failed") and status in {"video","audio_source"}:
                item["download_failed"]=False
                stage["errors"]=max(0,stage["errors"]-1)
            if item.get("download_counted") or status not in {"video","audio_source","skipped","failed","problematic"}:
                return
            item["download_counted"]=True
            stage["done"]=min(stage["total"],stage["done"]+1)
            item["download_failed"]=status in {"failed","problematic"}
            stage["errors"]+=item["download_failed"]
            stage["completed_at"]=monotonic()
            if stage["total"]:
                stage["peak"]=max(stage["peak"],stage["done"]/stage["total"])

    def end(self,key,state="done"):
        with self.lock:
            stage=self.stages.get(key)
            if stage is None or self.outcome is not None:
                return
            if stage["state"] in {"done","partial","failed","cancelled","skipped","not_run"}:
                return
            if state=="done":
                stage["done"]=stage["total"]
            stage.update(state=state,end=monotonic())
            self.batch_events.append((STAGES[key],state,monotonic()-self.started))
            if self.active==key:
                self.active=None
                self.operation_data=None

    def operation(self,title,detail,duration,output=None):
        with self.lock:
            if self.outcome is not None:
                return
            self.operation_data={"title":title,"detail":detail,"duration":duration,"output":output,
                                 "start":monotonic(),"seconds":None,"speed":"","at":None,
                                 "size":None,"samples":deque(maxlen=30)}

    def clear_operation(self):
        with self.lock:
            self.operation_data=None

    def sample(self,seconds,speed):
        with self.lock:
            op=self.operation_data
            if op is None:
                return
            if seconds is not None and math.isfinite(seconds):
                op["seconds"]=max(op["seconds"] or 0,seconds)
            op.update(speed=speed,at=monotonic())
            stage=self.stages.get(self.active)
            if stage and stage["state"]=="active" and op["duration"]>0 and op["seconds"] is not None:
                fraction=min(0.99,max(0,op["seconds"]/op["duration"]))
                stage["peak"]=max(stage["peak"],min(0.99,(stage["done"]+fraction)/max(1,stage["total"])))
            try:
                value=float(speed.removesuffix("x"))
                if math.isfinite(value) and value>0:
                    op["samples"].append(value)
            except (ValueError,AttributeError):
                pass

    def size(self,value):
        with self.lock:
            if self.operation_data is not None and value is not None and value>=0:
                self.operation_data["size"]=value

    def event(self,url,label):
        if not url:
            return
        with self.lock:
            item=self.files.setdefault(url,{"events":deque(maxlen=80),"attempts":0})
            events=item["events"]
            if not events or events[-1][0]!=label:
                events.append((label,monotonic()))
            if item.get("activity")!=label:
                item["eta"]=""
            item["activity"]=label
            item["activity_at"]=monotonic()

    def attempt(self,url):
        if not url: return
        with self.lock:
            item=self.files.setdefault(url,{"events":deque(maxlen=80),"attempts":0})
            item["attempts"]+=1
            self.event(url,f"Попытка загрузки {item['attempts']}")

    def download_line(self,url,line):
        if not url: return
        lower=line.casefold()
        if "[merger] merging formats" in lower:
            label="Объединение дорожек в MP4"
        elif "[videoconvertor]" in lower or "[videoremuxer]" in lower:
            label="Подготовка контейнера MP4"
        elif "retrying" in lower:
            label="Повторная попытка yt-dlp"
        elif "[download] destination:" in lower:
            label="Скачивание дорожки"
        elif "[download]" in lower and "%" in line:
            label="Скачивание дорожки"
        elif "[youtube]" in lower and ("extracting" in lower or "downloading" in lower):
            label="Получение данных о видео"
        else:
            return
        with self.lock:
            self.event(url,label)
            item=self.files[url]
            match=re.search(r"\bETA\s+(\d+(?::\d+){1,2})",line)
            item["eta"]=match.group(1) if match else ""

    def source(self,url,path,kind,duration=None):
        if not url or path is None: return
        size=file_size(path)
        with self.lock:
            item=self.files.setdefault(url,{"events":deque(maxlen=80),"attempts":0})
            item[kind]=(str(path),size)
            if duration is not None and math.isfinite(duration) and duration>0:
                item["duration"]=duration

    def video_duration(self,path,duration):
        if duration is None or not math.isfinite(duration) or duration<=0: return
        with self.lock:
            for item in self.files.values():
                if item.get("MP4",(None,))[0]==str(path):
                    item["duration"]=duration
                    break

    def forget(self,url):
        with self.lock:
            item=self.files.get(url,{})
            item.pop("MP4",None)
            item.pop("MP3",None)

    def publication(self,paths,inputs):
        measured={str(p):file_size(p) for p in paths}
        with self.lock:
            self.outputs=measured
            self.merge_inputs=inputs

    def finish(self,outcome):
        with self.lock:
            self.outcome=outcome
            self.ended=monotonic()
            for stage in self.stages.values():
                if stage["state"]=="active":
                    stage.update(state="cancelled" if outcome=="cancelled" else "failed" if outcome=="failed" else "not_run",end=self.ended)
                elif stage["state"]=="waiting":
                    stage.update(state="not_run",end=self.ended)
            self.active=None
            self.operation_data=None

    def activity_snapshot(self,url):
        with self.lock:
            item=self.files.get(url)
            if not item or not self.stages: return None
            label=item.get("activity","")
            short={"Объединение дорожек в MP4":"Сборка MP4","Подготовка контейнера MP4":"Подготовка MP4",
                   "Повторная попытка yt-dlp":"Повтор yt-dlp","Перепаковка в MP4":"Перепаковка MP4",
                   "Перекодирование в MP4":"Перекодирование MP4"}
            detail=f"Попыток: {item['attempts']}" if item["attempts"] else ""
            idle=monotonic()-item.get("activity_at",monotonic())
            if item.get("eta") and label=="Скачивание дорожки" and idle<5: detail+=f" · ETA {item['eta']}"
            if idle>=15: detail+=f" · без обновлений {int(idle)//5*5} с"
            return short.get(label,""),detail

    def file_snapshot(self,url):
        with self.lock:
            item=self.files.get(url)
            if not item: return None
            now=self.ended or monotonic()
            events=list(item["events"])
            return {**item,"events":tuple((label,max(0,(events[i+1][1] if i+1<len(events) else now)-start))
                                            for i,(label,start) in enumerate(events)),
                    "idle":max(0,now-item.get("activity_at",now))}

    def snapshot(self):
        with self.lock:
            if not self.stages: return None
            now=self.ended or monotonic()
            op=self.operation_data
            details=None
            if op:
                duration=op["duration"]
                eta=None
                if op["at"] is not None and now-op["at"]<=5 and op["seconds"] is not None and duration>0:
                    try:
                        speed=float(op["speed"].removesuffix("x"))
                        if math.isfinite(speed) and speed>0:
                            eta=max(0,(duration-op["seconds"])/speed)
                    except (ValueError,AttributeError): pass
                details={**op,"samples":tuple(op["samples"]),"elapsed":max(0,now-op["start"]),"eta":eta}
            rows=[]
            progress=0
            for key,stage in self.stages.items():
                state=stage["state"]
                done,total=stage["done"],stage["total"]
                fraction=1 if state in {"done","partial","skipped"} else max(stage["peak"],done/total if total else 0)
                if state=="active" and details and key==self.active and details["duration"]>0 and details["seconds"] is not None:
                    fraction=max(fraction,min(0.99,(done+min(0.99,max(0,details["seconds"]/details["duration"])))/max(1,total)))
                progress+=min(1,fraction)
                elapsed=(stage["end"] or now)-stage["start"] if stage["start"] is not None else None
                label = "Скачивание звука" if key == "download" and self.mode == "audio" else STAGES[key]
                rows.append((key,label,state,done,total,stage["errors"],elapsed))
            percent=100 if self.outcome=="completed" and all(s["state"] in {"done","skipped"} for s in self.stages.values()) else min(99,int(100*progress/len(rows)))
            files={path:size for item in self.files.values() for kind in ("MP4","MP3")
                   for path,size in ([item[kind]] if kind in item else [])}
            files.update(self.outputs)
            queue_eta=None
            final_key=next(reversed(self.stages))
            final=self.stages[final_key]
            if (self.outcome is None and self.active==final_key and final["state"]=="active"
                    and final["done"]>=2 and final["completed_at"] is not None and final["total"]>final["done"]):
                average=(final["completed_at"]-final["start"])/final["done"]
                if average>0 and now-final["completed_at"]<=2*average:
                    queue_eta=max(0,average*(final["total"]-final["done"])-(now-final["completed_at"]))
            return {"stages":tuple(rows),"percent":percent,"operation":details,"outcome":self.outcome,
                    "queue_eta":queue_eta,"error_count":sum(s["errors"] for s in self.stages.values())
                    +sum(s["state"]=="failed" and not s["errors"] for s in self.stages.values()),
                    "elapsed":max(0,now-self.started),"directory":self.directory,"free":self.free,
                    "outputs":tuple(self.outputs),"merge_inputs":self.merge_inputs,
                    "total_size":sum(size for size in files.values() if size is not None),
                    "size_unknown":sum(size is None for size in files.values()),
                    "free_age":None if self.disk_at is None else max(0,now-self.disk_at),
                    "mp4":sum("MP4" in f for f in self.files.values()),
                    "mp3":sum("MP3" in f for f in self.files.values()),
                    "events":tuple(self.batch_events)}
