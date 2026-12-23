"""Skip the pharmacy audit when nothing it reads has changed. Usage: python pha_gate.py check | commit"""
import hashlib, json, os, sys, urllib.request

def rpc(fn, body):
    key = os.environ['SUPABASE_SERVICE_ROLE_KEY']
    req = urllib.request.Request(f"{os.environ['SUPABASE_URL'].rstrip('/')}/rest/v1/rpc/{fn}", json.dumps(body).encode(),
                                 {'apikey': key, 'Authorization': 'Bearer ' + key, 'Content-Type': 'application/json'})
    with urllib.request.urlopen(req, timeout=300) as r:
        return json.load(r)

def output(**kv):
    with open(os.environ['GITHUB_OUTPUT'], 'a') as f:
        f.writelines(f'{k}={v}\n' for k, v in kv.items())

if sys.argv[1] == 'check':
    # a change to the matching rules also counts as a change
    code = hashlib.sha256(b''.join(open(p, 'rb').read() for p in ('ph_audit_core.py', 'ph_audit_run.py', 'ph_audit_shard.py'))).hexdigest()
    r = rpc('pha_gate_check', {'p_code_version': code, 'p_force': os.environ.get('PHA_FORCE') == 'true'})
    output(changed=str(r['changed']).lower(), fp=r['fp'], started=r['started'])
    print('Inputs changed: running the audit.' if r['changed'] else 'Nothing changed since the last successful run: skipped.')
    if not r['changed'] and os.environ.get('GITHUB_STEP_SUMMARY'):
        with open(os.environ['GITHUB_STEP_SUMMARY'], 'a') as f: f.write('## Pharmacy audit: skipped\n\nNothing changed since the last successful run. Tick **force** to run it anyway.\n')
else:
    saved = rpc('pha_gate_commit', {'p_fp': os.environ['FP'], 'p_since': os.environ['STARTED']})
    print('Saved.' if saved else 'No finished run found: the next run will try again.')
