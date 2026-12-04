#!/usr/bin/env python3
"""Run JavaScript in exactly ONE regular-Chrome tab (by id) via AppleScript.

Usage: fetc_tab_js.py TAB_ID [file.js]   (JS from stdin when no file)
The JS must be synchronous and return a string (AppleScript does not await
Promises). Never use this to type card data, CVV or OTP.
"""
import base64, os, pathlib, subprocess, sys

tab = sys.argv[1]
if not tab.isdigit():
    sys.exit('tab id must be numeric')
js = pathlib.Path(sys.argv[2]).read_text('utf-8') if len(sys.argv) > 2 else sys.stdin.read()
work = pathlib.Path(os.environ.get('TMPDIR', '/tmp')) / 'fetc'
work.mkdir(parents=True, exist_ok=True)
b64file = work / ('js-%d.b64' % os.getpid())
b64file.write_text(base64.b64encode(js.encode('utf-8')).decode('ascii'))
# base64 is read from a file: long base64 inline in osascript breaks parsing.
script = ('set b64 to read POSIX file "%s" as \u00abclass utf8\u00bb\n'
          'set jsCode to "eval(decodeURIComponent(escape(atob(\'" & b64 & "\'))))"\n'
          'tell application "Google Chrome"\n'
          'set res to "__TAB_NOT_FOUND__"\n'
          'repeat with w in windows\n'
          'repeat with t in tabs of w\n'
          'if (id of t as text) is "%s" then set res to (execute t javascript jsCode)\n'
          'end repeat\n'
          'end repeat\n'
          'return res\n'
          'end tell\n') % (b64file, tab)
try:
    p = subprocess.run(['/usr/bin/osascript'], input=script.encode('utf-8'),
                       capture_output=True, timeout=90)
finally:
    b64file.unlink(missing_ok=True)
sys.stdout.write(p.stdout.decode('utf-8'))
if p.returncode:
    sys.stderr.write(p.stderr.decode('utf-8'))
    sys.exit(p.returncode)
