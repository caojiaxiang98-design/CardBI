"""Offline proxy boundary regression with vendor-like native writes and maps."""

from pathlib import Path
import shutil
import subprocess

ROOT = Path(__file__).resolve().parents[2]


def test_shell_proxy_contract():
    node = shutil.which("node")
    assert node
    script = r"""
const assert=require('node:assert/strict'),fs=require('node:fs');
let observer,widget,proxy;
class Element {
 constructor(){this.attrs={};this.listeners={};this.options=[];this.disabled=false;this.hidden=false;this.classList={toggle(){},remove(){}};this.ownerDocument=doc;}
 getAttribute(k){return this.attrs[k]??null} setAttribute(k,v){this.attrs[k]=v} removeAttribute(k){delete this.attrs[k]}
 addEventListener(k,f){(this.listeners[k]??=[]).push(f)} removeEventListener(k,f){this.listeners[k]=this.listeners[k].filter(x=>x!==f)}
 dispatchEvent(e){for(const f of this.listeners[e.type]||[])f(e)}
 matches(){return this.disabled||fieldset.disabled} after(p){proxy=p} remove(){this.removed=true}
}
const doc={createElement:()=>new Element(),defaultView:{Event:class{constructor(type,opts){this.type=type;this.bubbles=opts.bubbles}}}};
const host=new Element(),select=new Element(),fieldset=new Element();select.multiple=true;
const keys=['__proto__','constructor','hasOwnProperty','cardbi:__proto__','001'];
select.options=keys.map(value=>({value,text:value,selected:false,disabled:false}));
select.setAttribute('aria-label','Institutions');
const nodes=[...select.options];
host.querySelector=()=>null;host.querySelectorAll=q=>q==='select[data-search-select]'?[select]:[];
global.window=global;
global.MutationObserver=class{constructor(f){observer=this;this.f=f}observe(){}disconnect(){this.dead=true}};
global.TomSelect=class{
 constructor(el,config){widget=this;this.el=el;this.options={};this.items=[];this.config=config;this.listeners={}}
 on(k,f){this.listeners[k]=f} off(k){delete this.listeners[k]}
 addOption(o){assert.equal(this.options.hasOwnProperty(o.value),false);this.options[o.value]=o}
 updateOption(k,o){this.options[k]=o} removeOption(k){delete this.options[k]}
 setValue(items,silent){this.items=items;this.el.options=items.map(value=>({value,selected:true}));if(!silent)this.listeners.change()}
 disable(){this.disabled=true;this.el.disabled=true} enable(){this.disabled=false;this.el.disabled=false}
 destroy(){this.dead=true}
};
eval(fs.readFileSync(process.argv[1],'utf8'));
const shell=CardBIDashboardShell.createDashboardShell(host);
assert.equal(proxy.getAttribute('aria-label'),'Institutions');
assert.equal(widget.config.create,false);
assert.equal(Object.keys(widget.options).length,keys.length);
let events=0;select.addEventListener('change',e=>{events++;assert.equal(e.bubbles,true)});
for(const key of keys){widget.setValue(['cardbi:'+key],false);assert.deepEqual(select.options.filter(o=>o.selected).map(o=>o.value),[key]);}
assert.equal(events,keys.length);assert.deepEqual(select.options,nodes);
const oldItems=widget.items;observer.f([]);assert.equal(widget.items,oldItems);
// Controller pagination reads the full native list, including unselected nodes.
select.options=[...select.options,{value:'page2',text:'Page 2',selected:false,disabled:false}];observer.f([]);
assert.equal(select.options.length,6);assert.equal(Object.keys(widget.options).length,6);
fieldset.disabled=true;observer.f([]);assert.equal(widget.disabled,true);assert.equal(select.disabled,false);
observer.f([]);fieldset.disabled=false;observer.f([]);assert.equal(widget.disabled,false);
select.disabled=true;observer.f([]);assert.equal(widget.disabled,true);
select.disabled=false;observer.f([]);assert.equal(widget.disabled,false);
widget.setValue([],false);assert.equal(select.options.some(o=>o.selected),false);assert.equal(select.options.length,6);
shell.dispose();shell.dispose();assert.equal(proxy.removed,true);assert.equal(widget.dead,true);assert.equal(observer.dead,true);
assert.equal(select.hidden,false);assert.equal(select.getAttribute('aria-hidden'),null);assert.equal(select.getAttribute('tabindex'),null);
"""
    result = subprocess.run(
        [node, "-e", script, str(ROOT / "src/cardbi/web/static/dashboard-shell.js")],
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr
