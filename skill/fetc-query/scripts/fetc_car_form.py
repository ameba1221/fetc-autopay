#!/usr/bin/env python3
"""Fill plate + authorized owner id into the visible car-query form (sForm3)
of one Chrome tab and save the captcha image for visual reading.

Usage: fetc_car_form.py TAB_ID PLATE
Prints {ok, form, saved:<png path>}; owner id is read locally from the private
owner file (fetc_owner.py), never printed. Without a usable owner file it
prints {"err": "owner_file_missing" | "owner_file_insecure" | ...} and exits 4.
Then fill carLogin_validateCode and click the site's own
recaptchaLoginSubmit('sForm3',...) anchor with element.click().
"""
import base64, json, os, pathlib, subprocess, sys

HERE = pathlib.Path(__file__).resolve().parent
tab, plate = sys.argv[1], sys.argv[2]
sys.path.insert(0, str(HERE))
from fetc_owner import OwnerFileError, load_owner_cin
try:
    cin = load_owner_cin()
except OwnerFileError as error:
    print(json.dumps({'err': str(error)}))
    sys.exit(4)
JS = """(()=>{
const vis=n=>n&&n.getClientRects().length>0&&getComputedStyle(n).visibility==='visible';
const forms=[...document.forms].filter(f=>vis(f)&&f.querySelector('#carLogin_cln'));
if(forms.length!==1) return JSON.stringify({err:'forms',n:forms.length});
const f=forms[0]; const q=s=>[...f.querySelectorAll(s)].filter(vis)[0];
const cln=q('#carLogin_cln'), cin=q('#carLogin_cin'), vc=q('#carLogin_validateCode');
if(!cln||!cin||!vc) return JSON.stringify({err:'fields'});
const set=(n,v)=>{n.focus();n.value=v;n.dispatchEvent(new Event('input',{bubbles:true}));n.dispatchEvent(new Event('change',{bubbles:true}));n.blur();};
set(cln,__PLATE__); set(cin,__CIN__); vc.value='';
const img=[...document.querySelectorAll('img.vcodeImage')].filter(vis)[0];
if(!img||!img.complete) return JSON.stringify({err:'img'});
const c=document.createElement('canvas');c.width=img.naturalWidth;c.height=img.naturalHeight;
c.getContext('2d').drawImage(img,0,0);
return JSON.stringify({ok:true,form:f.id,img:c.toDataURL('image/png')});
})()""".replace('__PLATE__', json.dumps(plate)).replace('__CIN__', json.dumps(cin))
out = subprocess.run([sys.executable, str(HERE / 'fetc_tab_js.py'), tab], input=JS.encode(),
                     capture_output=True).stdout.decode()
d = json.loads(out)
if d.get('img'):
    png = pathlib.Path(os.environ.get('TMPDIR', '/tmp')) / 'fetc' / 'vcode.png'
    png.parent.mkdir(parents=True, exist_ok=True)
    png.write_bytes(base64.b64decode(d.pop('img').split(',', 1)[1]))
    d['saved'] = str(png)
print(json.dumps(d))
