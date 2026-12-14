import asyncio, csv, json, os, queue, threading, time, tkinter as tk
from tkinter import ttk, messagebox, filedialog, simpledialog
from pathlib import Path
from datetime import datetime
ROOT=Path(__file__).resolve().parent
CONFIG=ROOT/'switches.json'
LOG=ROOT/'events.csv'
BASE='1.3.6.1.'
OID={'name':BASE+'2.1.1.5.0','description':BASE+'2.1.1.1.0','uptime':BASE+'2.1.1.3.0','port':BASE+'2.1.31.1.1.1.1','descr':BASE+'2.1.2.2.1.2','admin':BASE+'2.1.2.2.1.7','oper':BASE+'2.1.2.2.1.8','entity':BASE+'2.1.47.1.1.1.1.7','class':BASE+'2.1.47.1.1.1.1.5','sensor_type':BASE+'2.1.99.1.1.1.1','sensor_scale':BASE+'2.1.99.1.1.1.2','sensor_precision':BASE+'2.1.99.1.1.1.3','sensor_value':BASE+'2.1.99.1.1.1.4','sensor_status':BASE+'2.1.99.1.1.1.5','fan':BASE+'4.1.9.9.117.1.4.1.1.1','power':BASE+'4.1.9.9.117.1.1.2.1.2'}

def stamp(): return datetime.now().isoformat(sep=' ',timespec='seconds')
def status(admin,oper):
    if admin=='2': return 'Disabled'
    if admin!='1': return 'Unknown'
    return {'1':'UP','2':'DOWN','3':'Testing','4':'Unknown','5':'Dormant','6':'Not present','7':'Lower layer down'}.get(oper,'Unknown')
def empty(d,state,error=''):
    return dict(device=d, state=state, error=error, name=d['name'], description='', uptime='', ports=[], hardware=[], checked=stamp())

async def poll(d, secret):
    from pysnmp.hlapi.v3arch.asyncio import (SnmpEngine, CommunityData, UsmUserData, UdpTransportTarget, ContextData, ObjectType, ObjectIdentity, get_cmd, bulk_walk_cmd, usmHMACSHAAuthProtocol, usmAesCfb128Protocol)
    r=empty(d,'Unknown'); engine=SnmpEngine()
    try:
        if d['version']=='3': auth=UsmUserData(d['user'],secret[0],secret[1],authProtocol=usmHMACSHAAuthProtocol,privProtocol=usmAesCfb128Protocol)
        else: auth=CommunityData(secret[0],mpModel=1)
        target=await UdpTransportTarget.create((d['host'],161),timeout=2,retries=1)
        args=(engine,auth,target,ContextData())
        def obj(key): return ObjectType(ObjectIdentity(OID[key]))
        def valid(v): return v.__class__.__name__ not in ('NoSuchObject','NoSuchInstance','EndOfMibView')
        e,s,i,vs=await get_cmd(*args,obj('name'),obj('description'),obj('uptime'),lookupMib=False)
        if e or s: return empty(d,'No response',str(e or s))
        vals=[v.prettyPrint() if valid(v) else '' for _,v in vs]
        r.update(state='Online',name=vals[0] or d['name'],description=vals[1],uptime=vals[2])
        async def walk(key):
            out={}; prefix=OID[key]+'.'
            async for e,s,i,vs in bulk_walk_cmd(*args,0,20,obj(key),lexicographicMode=False,lookupMib=False):
                if e or s:
                    r['error']+=f'{key}: {e or s}; '; break
                for oid,v in vs:
                    n=str(oid)
                    if n.startswith(prefix) and valid(v): out[n[len(prefix):]]=v.prettyPrint()
                if len(out)>10000: break
            return out
        # Sequential walks on each switch; switches are polled concurrently.
        names=await walk('port'); desc=await walk('descr'); adm=await walk('admin'); op=await walk('oper')
        for idx in sorted(set(names)|set(desc)|set(adm)|set(op),key=lambda x:tuple(map(int,x.split('.')))):
            r['ports'].append((idx,names.get(idx) or desc.get(idx,idx),adm.get(idx,'?'),op.get(idx,'?'),status(adm.get(idx),op.get(idx))))
        ent=await walk('entity'); classes=await walk('class'); types=await walk('sensor_type'); scales=await walk('sensor_scale'); prec=await walk('sensor_precision'); values=await walk('sensor_value'); health=await walk('sensor_status')
        for idx in sorted(set(types)|set(health)):
            typ=types.get(idx,'?'); unit={'8':'°C','10':'RPM','4':'V AC','5':'V DC','6':'A','7':'W','9':'% RH'}.get(typ,'raw')
            value=values.get(idx,'Unknown')
            try:
                exponent=(int(scales[idx])-9)*3-int(prec[idx]); value=f'{int(value)*10**exponent:.4g} {unit}'
            except (ValueError,KeyError,OverflowError): value=f'{value} (raw)'
            r['hardware'].append((ent.get(idx,'Sensor '+idx),{'1':'Sensor operational','2':'Unavailable','3':'Sensor nonoperational'}.get(health.get(idx),'Unknown'),value))
        if 'Cisco' in r['description'] or d.get('vendor','').lower()=='cisco':
            fan=await walk('fan'); power=await walk('power')
        else: fan={}; power={}
        for idx,v in fan.items(): r['hardware'].append((ent.get(idx,'Fan '+idx),{'1':'Unknown','2':'Normal','3':'Fan down','4':'Faulty'}.get(v,'Unknown ('+v+')'),''))
        for idx,v in power.items(): r['hardware'].append((ent.get(idx,'Power '+idx),{'1':'Off / denied','2':'On','3':'Off','4':'Off','5':'Off','6':'Off','8':'Faulty','9':'Faulty'}.get(v,'Unknown ('+v+')'),'Cisco FRU state '+v))
        for idx,cl in classes.items():
            if (cl=='7' and idx not in fan) or (cl=='6' and idx not in power): r['hardware'].append((ent.get(idx,('Fan ' if cl=='7' else 'Power supply ')+idx),'Status unavailable','Inventory only'))
        return r
    except Exception as exc:
        if r['state']=='Online': r['error']+=str(exc); return r
        return empty(d,'Poll error',str(exc))
    finally:
        engine.close_dispatcher()

async def batch(devices,secrets,demo):
    if demo:
        rows=[]
        for i in range(4):
            d={'name':f'DEMO-SW-{i+1:02}','host':f'192.0.2.{i+1}','location':['Core','Library','Medicine','Administration'][i]}; r=empty(d,'Online' if i!=3 else 'No response','Simulated data only'); r['uptime']='2 days'; r['description']='Simulated switch'
            if i!=3:
                r['ports']=[(str(p),f'Gi1/0/{p}','1','1' if p%4 else '2','UP' if p%4 else 'DOWN') for p in range(1,25)]
                r['hardware']=[('Fan 1','Faulty' if i==2 else 'Normal',''),('Power supply 1','On',''),('Temperature','Sensor operational','38 °C')]
            rows.append(r)
        return rows
    sem=asyncio.Semaphore(5)
    async def one(d):
        async with sem:
            if d['host'] not in secrets: return empty(d,'Credentials needed')
            try: return await asyncio.wait_for(poll(d,secrets[d['host']]),timeout=120)
            except Exception as e: return empty(d,'Poll error',str(e) or type(e).__name__)
    return await asyncio.gather(*(one(d) for d in devices))

class App(tk.Tk):
    def __init__(self):
        super().__init__(); self.title('University Network Monitor'); self.geometry('1250x780'); self.minsize(880,600); self.configure(bg='#eef2f7')
        self.devices=[]; self.secrets={}; self.results=[]; self.previous={}; self.q=queue.Queue(); self.busy=False; self.demo=False; self.auto=tk.BooleanVar(value=False); self.interval=tk.StringVar(value='60'); self.next_poll=0
        if CONFIG.exists():
            try: self.devices=json.loads(CONFIG.read_text())
            except Exception as e: messagebox.showerror('Inventory',str(e))
        style=ttk.Style(self); style.theme_use('clam'); style.configure('Treeview',rowheight=27,font=('Segoe UI',10)); style.configure('Treeview.Heading',font=('Segoe UI',10,'bold')); style.configure('TButton',padding=6)
        head=tk.Frame(self,bg='#14283f'); head.pack(fill='x'); tk.Label(head,text='UNIVERSITY  /  NETWORK OPERATIONS',font=('Segoe UI',20,'bold'),fg='white',bg='#14283f').pack(anchor='w',padx=18,pady=(16,2)); tk.Label(head,text='Switch availability • Interface status • Hardware health',fg='#bdd0e5',bg='#14283f',font=('Segoe UI',11)).pack(anchor='w',padx=18,pady=(0,14))
        bar=ttk.Frame(self,padding=8); bar.pack(fill='x')
        for title,fn in [('Add switch',self.add),('Remove switch',self.remove),('Set credentials',self.credentials),('Refresh now',self.refresh),('Demo mode',self.toggle_demo),('Export CSV',self.export)]: ttk.Button(bar,text=title,command=fn).pack(side='left',padx=3)
        ttk.Checkbutton(bar,text='Auto refresh',variable=self.auto,command=self.auto_changed).pack(side='left',padx=7); ttk.Entry(bar,textvariable=self.interval,width=5).pack(side='left'); ttk.Label(bar,text='sec').pack(side='left')
        cards=tk.Frame(self,bg='#eef2f7'); cards.pack(fill='x',padx=10,pady=6); self.metrics=[]
        for title in ['MONITORED','ONLINE','NO RESPONSE / ERROR','PORTS UP','PORTS DOWN','HARDWARE FAULTS']:
            f=tk.Frame(cards,bg='white',padx=12,pady=8); f.pack(side='left',expand=True,fill='x',padx=4); tk.Label(f,text=title,bg='white',fg='#50647a',font=('Segoe UI',9,'bold')).pack(anchor='w'); l=tk.Label(f,text='0',bg='white',fg='#14283f',font=('Segoe UI',24,'bold')); l.pack(anchor='w'); self.metrics.append(l)
        pane=ttk.Panedwindow(self,orient='vertical'); pane.pack(fill='both',expand=True,padx=12,pady=8); top=ttk.Frame(pane); bottom=ttk.Frame(pane); pane.add(top,weight=2); pane.add(bottom,weight=3)
        self.switches=self.tree(top,['Name','IP / Host','Location','Status','Up','Down','Disabled','Hardware','Last checked'],[155,125,115,135,55,55,65,145,150]); self.switches.bind('<<TreeviewSelect>>',self.detail)
        self.detail_label=ttk.Label(bottom,text='Select a switch to inspect details',wraplength=1100); self.detail_label.pack(fill='x',pady=5)
        tabs=ttk.Notebook(bottom); tabs.pack(fill='both',expand=True); p=ttk.Frame(tabs); h=ttk.Frame(tabs); e=ttk.Frame(tabs); tabs.add(p,text='Interfaces'); tabs.add(h,text='Hardware health'); tabs.add(e,text='Events (current session)')
        self.ports=self.tree(p,['Index','Interface','Admin','Operational','Status'],[80,220,100,100,160]); self.hardware=self.tree(h,['Component','Health','Reading'],[280,220,180]); self.events=self.tree(e,['Time','Switch','Component','Previous','Current'],[170,130,200,130,150]); self.footer=ttk.Label(self,text='Ready — add switches or select Demo mode',padding=8); self.footer.pack(fill='x'); self.show_inventory(); self.after(250,self.tick)
    def tree(self,parent,cols,widths):
        f=ttk.Frame(parent); f.pack(fill='both',expand=True); t=ttk.Treeview(f,columns=cols,show='headings',selectmode='browse'); sy=ttk.Scrollbar(f,orient='vertical',command=t.yview); sx=ttk.Scrollbar(f,orient='horizontal',command=t.xview); t.configure(yscrollcommand=sy.set,xscrollcommand=sx.set); t.grid(row=0,column=0,sticky='nsew'); sy.grid(row=0,column=1,sticky='ns'); sx.grid(row=1,column=0,sticky='ew'); f.rowconfigure(0,weight=1); f.columnconfigure(0,weight=1)
        for c,w in zip(cols,widths): t.heading(c,text=c); t.column(c,width=w,minwidth=45)
        for tag,color in [('good','#d9f3e5'),('bad','#fce1e1'),('unknown','#fff0cb'),('disabled','#e6eaf0')]: t.tag_configure(tag,background=color)
        return t
    def save(self): CONFIG.write_text(json.dumps(self.devices,indent=2))
    def selected(self):
        s=self.switches.selection(); return s[0] if s else None
    def add(self):
        if self.busy or self.demo: return messagebox.showinfo('Wait','Finish refresh or exit demo first.')
        host=simpledialog.askstring('Add switch','Management IP or hostname:',parent=self)
        if not host or not host.strip(): return
        host=host.strip()
        if any(d['host']==host for d in self.devices): return messagebox.showerror('Duplicate','Switch already exists.')
        name=simpledialog.askstring('Add switch','Display name:',initialvalue=host,parent=self); location=simpledialog.askstring('Add switch','Building / location:',parent=self); ver=simpledialog.askstring('SNMP','Version: 3 (SHA/AES128) or 2c:',initialvalue='3',parent=self)
        if ver not in ('3','2c'): return
        user=simpledialog.askstring('SNMPv3','SNMP username:',parent=self) if ver=='3' else ''
        if ver=='3' and not user: return
        vendor=simpledialog.askstring('Vendor','Manufacturer (Cisco, Aruba, HP, etc.):',parent=self) or ''
        self.devices.append(dict(host=host,name=name or host,location=location or '',version=ver,user=user,vendor=vendor)); self.save(); self.show_inventory(); self.switches.selection_set(host); self.credentials()
    def remove(self):
        host=self.selected()
        if self.busy or self.demo or not host: return
        if messagebox.askyesno('Remove',f'Remove {host} from monitoring?'):
            self.devices=[d for d in self.devices if d['host']!=host]; self.secrets.pop(host,None); self.results=[r for r in self.results if r['device']['host']!=host]; self.previous={k:v for k,v in self.previous.items() if k[0]!=host}; self.save(); self.show_inventory()
    def credentials(self):
        if self.demo or self.busy: return
        d=next((d for d in self.devices if d['host']==self.selected()),None)
        if not d: return messagebox.showinfo('Credentials','Select a switch first.')
        a=simpledialog.askstring('Credentials','SNMP authentication password:' if d['version']=='3' else 'Read-only SNMP community:',show='*',parent=self)
        if not a: return
        b=simpledialog.askstring('Credentials','SNMP privacy password:',show='*',parent=self) if d['version']=='3' else ''
        if d['version']=='3' and not b: return
        self.secrets[d['host']]=(a,b); self.footer.config(text='Credentials stored in memory for this session only.')
    def toggle_demo(self):
        if self.busy: return
        self.demo=not self.demo; self.results=[]; self.show_inventory(); self.refresh()
    def auto_changed(self): self.next_poll=0
    def refresh(self):
        if self.busy: return
        self.busy=True; self.footer.config(text='Polling switches…' + (' (DEMO)' if self.demo else '')); devices=list(self.devices); secrets=dict(self.secrets); demo=self.demo
        def worker():
            try: self.q.put((True,asyncio.run(batch(devices,secrets,demo))))
            except Exception as e: self.q.put((False,str(e)))
        threading.Thread(target=worker,daemon=True).start()
    def tick(self):
        try:
            ok,data=self.q.get_nowait(); self.busy=False
            if ok: self.results=data; self.record(); self.show_inventory(); self.footer.config(text=f'{"DEMO — simulated data only" if self.demo else "Last refresh"}: {stamp()}')
            else: self.footer.config(text='Error: '+data)
            try: seconds=max(30,int(self.interval.get()))
            except ValueError: seconds=60
            self.next_poll=time.monotonic()+seconds
        except queue.Empty: pass
        if self.auto.get() and not self.busy and time.monotonic()>=self.next_poll: self.refresh()
        self.after(250,self.tick)
    def record(self):
        if self.demo: return
        for r in self.results:
            host=r['device']['host']; items=[('Switch',r['state'])]
            if r['state']=='Online': items += [('Port '+p[0]+' '+p[1],p[4]) for p in r['ports']]+[(f'Hardware {i}: '+h[0],h[1]) for i,h in enumerate(r['hardware'])]
            for name,value in items:
                key=(host,name); old=self.previous.get(key); self.previous[key]=value
                if old is None or old==value: continue
                row=(stamp(),host,name,old,value); self.events.insert('',0,values=row)
                try:
                    new=not LOG.exists()
                    with LOG.open('a',newline='',encoding='utf-8') as f:
                        w=csv.writer(f)
                        if new: w.writerow(['Time','Switch','Component','Previous','Current'])
                        w.writerow(row)
                except OSError as e: self.footer.config(text='Log error: '+str(e))
    def show_inventory(self):
        selected=self.selected(); self.switches.delete(*self.switches.get_children()); data={r['device']['host']:r for r in self.results}; rows=[r['device'] for r in self.results] if self.demo else self.devices
        for d in rows:
            r=data.get(d['host'],empty(d,'Not polled')); p=r['ports']; faults=sum(h[1] in ('Faulty','Fan down','Sensor nonoperational') for h in r['hardware']); hw=f'{faults} fault(s)' if faults else ('Reported' if r['hardware'] else 'Unavailable'); tag='bad' if faults or r['state']=='No response' else ('good' if r['state']=='Online' else 'unknown'); counts=[sum(x[4]==s for x in p) for s in ('UP','DOWN','Disabled')] if p else ['—']*3
            self.switches.insert('','end',iid=d['host'],values=(r['name'],d['host'],d.get('location',''),r['state'],*counts,hw,r['checked'] if d['host'] in data else '—'),tags=(tag,))
        totals=[len(rows),sum(r['state']=='Online' for r in self.results),sum(r['state'] in ('No response','Poll error') for r in self.results),sum(p[4]=='UP' for r in self.results for p in r['ports']),sum(p[4]=='DOWN' for r in self.results for p in r['ports']),sum(h[1] in ('Faulty','Fan down','Sensor nonoperational') for r in self.results for h in r['hardware'])]
        for l,v in zip(self.metrics,totals): l.config(text=str(v))
        if selected and self.switches.exists(selected): self.switches.selection_set(selected)
        elif rows: self.switches.selection_set(rows[0]['host'])
        self.detail()
    def detail(self,event=None):
        self.ports.delete(*self.ports.get_children()); self.hardware.delete(*self.hardware.get_children()); r=next((r for r in self.results if r['device']['host']==self.selected()),None)
        if not r: self.detail_label.config(text='No readings yet. Set credentials and refresh.'); return
        self.detail_label.config(text=f"{r['name']} | Uptime (SNMP ticks or formatted): {r['uptime'] or 'Unavailable'} | {r['description']}\n{r['error']}")
        for p in r['ports']: self.ports.insert('','end',values=p,tags=({'UP':'good','DOWN':'bad','Disabled':'disabled'}.get(p[4],'unknown'),))
        for h in r['hardware']: self.hardware.insert('','end',values=h,tags=('bad' if h[1] in ('Faulty','Fan down','Sensor nonoperational') else 'good' if h[1] in ('Normal','On','Sensor operational') else 'unknown',))
        if not r['hardware']: self.hardware.insert('','end',values=('No hardware readings','Unavailable','Unsupported or not reachable'),tags=('unknown',))
    def export(self):
        if not self.results: return messagebox.showinfo('Export','Refresh first.')
        path=filedialog.asksaveasfilename(defaultextension='.csv',filetypes=[('CSV','*.csv')]);
        if not path: return
        try:
            with open(path,'w',newline='',encoding='utf-8-sig') as f:
                w=csv.writer(f); w.writerow(['Mode','Checked','Switch','IP','Location','Switch status','Type','Component','Status','Reading'])
                for r in self.results:
                    d=r['device']; prefix=['DEMO' if self.demo else 'LIVE',r['checked'],r['name'],d['host'],d.get('location',''),r['state']]; w.writerow(prefix+['Switch',r['description'],r['state'],r['uptime']]);
                    for p in r['ports']: w.writerow(prefix+['Port',p[1],p[4],f'admin={p[2]}, oper={p[3]}'])
                    for h in r['hardware']: w.writerow(prefix+['Hardware',*h])
        except OSError as e: messagebox.showerror('Export',str(e))

if __name__=='__main__': App().mainloop()
