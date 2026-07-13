
import sys, json
sys.path.insert(0, "/home/jarrod/4tb/code/verity")
import netlock
netlock.install()
allow = netlock._load_allowlist()
ok = "api.minimax.io" in allow
print(json.dumps({"passed": ok, "detail": f"allowlist={allow}"}))
