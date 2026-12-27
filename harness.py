import os, subprocess, tempfile, time, sys, httpx
from contextlib import contextmanager

@contextmanager
def running():
    with tempfile.TemporaryDirectory() as root:
        env=dict(os.environ,DB=root+'/check.db')
        env.setdefault('GENIE_LOCAL_ONLY','1')
        url=os.getenv('BASE_URL','http://127.0.0.1:8765')
        proc=None
        if not os.getenv('BASE_URL'):
            proc=subprocess.Popen([sys.executable,'-m','uvicorn','main:app','--port','8765','--log-level','warning'],env=env)
        try:
            with httpx.Client(base_url=url,trust_env=False,timeout=15) as c:
                for _ in range(100):
                    try:
                        c.get('/')
                        break
                    except httpx.ConnectError:
                        time.sleep(.1)
                yield c,env['DB']
        finally:
            if proc:
                proc.terminate()
                proc.wait()
def account(c,p):
    return {'Authorization':'Bearer '+c.post('/api/eval/token',json=p).raise_for_status().json()['token']}
def turn(c,h,msg,approval=''):
    events=[__import__('json').loads(x) for x in c.post('/api/chat',headers=h,json=dict(message=msg,approval=approval)).raise_for_status().text.splitlines()]
    return ''.join(x.get('text','') for x in events),events[-1].get('result') or {},[x['tool'] for x in events if 'tool' in x]
