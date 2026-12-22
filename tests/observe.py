import json
import subprocess as sp
import threading
import time
from contextlib import contextmanager


@contextmanager
def observe(host, apps, neighbor):
    # Poll inside an unchanged application container, never publish a host port.
    observer = 'user' if 'api' in apps else 'api'
    ident = host.project + '-' + observer + '-1'
    stop = threading.Event()
    measurements = {key:[] for key in ['api','admin','user','neighbor']}
    routes = """Promise.all(['http://api:3000/health','http://admin/','http://user:3000/'].map(
      async url=>{try{return (await fetch(url,{redirect:'manual',signal:AbortSignal.timeout(750)})).status}
      catch{return 0}})).then(v=>console.log(JSON.stringify(v)))"""

    def poll():
        while not stop.is_set():
            now = time.monotonic()
            response = sp.run(['docker','exec',ident,'node','-e',routes],capture_output=True)
            codes = [0]*3 if response.returncode else json.loads(response.stdout)
            for key,code in zip(measurements,codes):
                measurements[key].append((now,code == 200))
            ok = sp.run(['docker','exec',neighbor,'pg_isready','-U','i2'],capture_output=True)
            measurements['neighbor'].append((now,ok.returncode == 0))
            stop.wait(.1)

    worker = threading.Thread(target=poll)
    worker.start()
    try:
        yield
    finally:
        stop.set()
        worker.join()
        for key,series in measurements.items():
            assert len(series)>1 and series[0][1] and series[-1][1]
            failures = [i for i,(_,ok) in enumerate(series) if not ok]
            window = 0 if not failures else series[failures[-1]+1][0]-series[failures[0]-1][0]
            print(apps[0], key, len(failures), '/', len(series), 'observed window', round(window,2),flush=True)
            if key == 'neighbor':
                assert not failures
