"""Queue processing overview and expandable file details, rendered only on Tk thread."""
import tkinter as tk
from tkinter import ttk
from pathlib import Path

STATE_LABELS={"waiting":"Ожидает","active":"В работе","done":"Готово","partial":"С ошибками",
              "failed":"Ошибка","cancelled":"Остановлено","skipped":"Пропущено","not_run":"Не запускалось"}

def elapsed_text(value):
    if value is None: return "—"
    seconds=max(0,int(value))
    hours, seconds=divmod(seconds,3600)
    minutes, seconds=divmod(seconds,60)
    return f"{hours:02d}:{minutes:02d}:{seconds:02d}"

def bytes_text(value):
    if value is None: return "—"
    for factor, unit in ((1024**3,"ГиБ"),(1024**2,"МиБ"),(1024,"КиБ")):
        if value>=factor: return f"{value/factor:.1f} {unit}"
    return f"{value} Б"

class ProcessingPanel:
    def __init__(self,parent,owner):
        self.owner=owner
        self.frame=ttk.Frame(parent,padding=(0,5,0,0))
        self.frame.grid(row=2,column=0,columnspan=2,sticky="ew")
        self.frame.columnconfigure(0,weight=1)
        self.summary=ttk.Label(self.frame,style="Muted.TLabel",width=1)
        self.summary.grid(row=0,column=0,sticky="ew")
        self.summary.bind("<Configure>",lambda e:self.summary.configure(wraplength=max(1,e.width-2)))
        self.toggle=ttk.Button(self.frame,text="Этапы ▾",style="Queue.TButton",command=self.switch)
        self.toggle.grid(row=0,column=1,sticky="e",padx=(8,0))
        self.body=ttk.Frame(self.frame)
        self.body.grid(row=1,column=0,columnspan=2,sticky="ew")
        self.body.columnconfigure(0,weight=1)
        self.labels=[]
        for i in range(5):
            label=ttk.Label(self.body,style="Muted.TLabel",width=1)
            label.grid(row=i,column=0,sticky="ew",pady=1)
            label.bind("<Configure>",lambda e,w=label:w.configure(wraplength=max(1,e.width-2)))
            self.labels.append(label)
        self.actions=ttk.Frame(self.body)
        self.actions.grid(row=5,column=0,sticky="ew")
        self.folder=ttk.Button(self.actions,text="Папка результата",style="Queue.TButton",command=self.open_folder)
        self.folder.pack(side="left")
        self.report=ttk.Button(self.actions,text="Отчёт / история",style="Queue.TButton",command=self.show_report)
        self.report.pack(side="left",padx=(5,0))
        self.resume=ttk.Button(self.actions,text="Продолжить очередь",style="Queue.TButton",
                               command=owner.resume_paused_download)
        self.resume.pack(side="left",padx=(5,0))
        self.resume.pack_forget()
        self.expanded=False
        self.body.grid_remove()
        self.frame.grid_remove()
        self.data=None
        self.last=None
        self.window=None

    def switch(self):
        self.expanded=not self.expanded
        self.toggle.configure(text="Этапы ▴" if self.expanded else "Этапы ▾")
        if self.expanded: self.body.grid()
        else: self.body.grid_remove()

    def update(self,data):
        self.data=data
        if data is None:
            self.frame.grid_remove()
            self.last=None
            return
        if self.last is None: self.frame.grid()
        completed=sum(row[2] in {"done","partial","skipped"} for row in data["stages"])
        total=len(data["stages"])
        outcome=data["outcome"]
        if outcome:
            label={"completed":"Итог","failed":"Итог с ошибками","cancelled":"Итог остановки"}.get(outcome,"Итог")
            summary=f"{label}: MP4 {data['mp4']} · MP3 {data['mp3']} · Результатов объединения {len(data['outputs'])} · Ошибок этапов {data['error_count']} · {bytes_text(data['total_size'])}"
            if data["size_unknown"]: summary+=" (часть размеров неизвестна)"
        else:
            summary=f"Этапов обработано: {completed}/{total}"
            summary+=f" · До конца ≈ {elapsed_text(data['queue_eta'])}" if data["queue_eta"] is not None else " · До конца: пока нет оценки"
        summary+=f" · Время {elapsed_text(data['elapsed'])}"
        if data["free"] is not None:
            summary+=f" · Свободно {bytes_text(data['free'])} (посл. замер)"
        lines=[]
        for _,name,state,done,count,errors,elapsed in data["stages"]:
            prefix="✓" if state=="done" else "●" if state=="active" else "!" if state in {"partial","failed"} else "–"
            text=f"{prefix}  {name} — {STATE_LABELS.get(state,state)}"
            if count: text+=f" · {done}/{count}"
            if errors: text+=f" · ошибок {errors}"
            if elapsed is not None: text+=f" · {elapsed_text(elapsed)}"
            lines.append((text,state))
        batch=getattr(self.owner,"_batch",None)
        resumable=(bool(outcome) and not self.owner.is_downloading and isinstance(batch,dict)
                   and not batch.get("resume_disabled") and batch.get("status") in {"active","paused","audio_pending"})
        key=(summary,tuple(lines),bool(data["directory"]),resumable)
        if key==self.last: return
        self.last=key
        self.summary.configure(text=summary)
        for i,label in enumerate(self.labels):
            if i>=len(lines): label.grid_remove(); continue
            text,state=lines[i]
            label.configure(text=text,foreground="#365a3a" if state in {"active","done"} else "#8d361d" if state in {"failed","partial"} else "#536157")
            label.grid()
        self.folder.state(["!disabled" if data["directory"] else "disabled"])
        if resumable: self.resume.pack(side="left",padx=(5,0))
        else: self.resume.pack_forget()

    def open_folder(self):
        data=self.data
        if data and data["directory"]:
            self.owner.open_folder_path(Path(data["directory"]), "результаты обработки")

    def show_report(self):
        data=self.data
        if not data: return
        window=tk.Toplevel(self.owner.root)
        window.title("Отчёт обработки ZeTer")
        window.geometry("650x440")
        window.transient(self.owner.root)
        frame=ttk.Frame(window,padding=12)
        frame.pack(fill="both",expand=True)
        text=tk.Text(frame,wrap="word",font=("Segoe UI",10),height=14)
        scroll=ttk.Scrollbar(frame,command=text.yview)
        text.configure(yscrollcommand=scroll.set)
        scroll.pack(side="right",fill="y"); text.pack(fill="both",expand=True)
        lines=[f"Время: {elapsed_text(data['elapsed'])}",f"MP4: {data['mp4']} · MP3: {data['mp3']}",
               f"Размер подтверждённых файлов: {bytes_text(data['total_size'])}",
               f"Ошибок этапов: {data['error_count']}"]
        if data["size_unknown"]: lines.append(f"Неизвестных размеров: {data['size_unknown']}")
        if data["merge_inputs"] is not None: lines.append(f"Объединено входных MP3: {data['merge_inputs']}")
        if data["outputs"]:
            lines+=["","Итоговые файлы:",*data["outputs"]]
        lines+=["","Этапы:"]
        for _,name,state,done,count,errors,elapsed in data["stages"]:
            counts=f" · {done}/{count}" if count else ""
            lines.append(f"{name}: {STATE_LABELS.get(state,state)}{counts} · ошибок {errors} · {elapsed_text(elapsed)}")
        lines+=["","История операций:"]
        lines.extend(f"{elapsed_text(at)}  {name}: {STATE_LABELS.get(state,state)}" for name,state,at in data["events"])
        text.insert("1.0","\n".join(lines)); text.configure(state="disabled")
        ttk.Button(window,text="Закрыть",command=window.destroy).pack(pady=(0,10))

class FileInspector:
    def __init__(self,parent,owner):
        self.owner=owner
        self.url=None
        self.last=None
        self.frame=ttk.Frame(parent,padding=(14,4,14,4))
        self.frame.grid(row=5,column=0,sticky="ew")
        self.frame.columnconfigure(0,weight=1)
        self.title=ttk.Label(self.frame,style="QueuePhase.TLabel",width=1)
        self.title.grid(row=0,column=0,sticky="ew")
        ttk.Button(self.frame,text="Свернуть",style="Queue.TButton",command=self.close).grid(row=0,column=1)
        body=ttk.Frame(self.frame)
        body.grid(row=1,column=0,columnspan=2,sticky="ew")
        self.text=tk.Text(body,height=5,wrap="word",font=("Segoe UI",9),state="disabled")
        scroll=ttk.Scrollbar(body,command=self.text.yview)
        self.text.configure(yscrollcommand=scroll.set)
        scroll.pack(side="right",fill="y"); self.text.pack(fill="both",expand=True)
        self.frame.grid_remove()

    def close(self):
        self.url=None
        self.last=None
        self.frame.grid_remove()

    def toggle(self,url):
        if self.url==url: self.close(); return
        self.url=url
        self.last=None
        self.frame.grid()
        self.update(getattr(self.owner,"_dashboard_session",None),self.owner._dashboard_rows)

    def update(self,session,rows):
        if self.url is None: return
        if self.url not in rows: self.close(); return
        status,title=rows[self.url]
        info=session.telemetry.file_snapshot(self.url) if session else None
        lines=[]
        if info:
            lines.append(f"Попыток yt-dlp: {info['attempts']} · Длительность: {elapsed_text(info.get('duration'))}")
            for kind in ("MP4","MP3"):
                if kind in info:
                    path,size=info[kind]
                    lines.append(f"{kind}: {Path(path).name} · {bytes_text(size)}")
            if status in {"starting","downloading","checking","audio"}:
                lines.append(f"Сейчас: {info.get('activity','')} · без обновлений {elapsed_text(info['idle'])}"+(f" · ETA {info['eta']}" if info.get("eta") and info["idle"]<5 else ""))
            if session.audio_error(self.url):
                lines.append("Причина: "+session.audio_error(self.url))
            lines+=["История этапов:"]
            events=info["events"]
            for i,(label,seconds) in enumerate(events):
                lines.append(f"  {label}"+(f" — {elapsed_text(seconds)}" if i<len(events)-1 or status in {"starting","downloading","checking","audio"} else ""))
        else: lines=["История появится после начала обработки этого файла."]
        key=(title,tuple(lines))
        if key==self.last: return
        self.last=key
        self.title.configure(text=title)
        old=self.text.yview()[0]
        self.text.configure(state="normal"); self.text.delete("1.0","end")
        self.text.insert("1.0","\n".join(lines)); self.text.configure(state="disabled")
        self.text.yview_moveto(old)
