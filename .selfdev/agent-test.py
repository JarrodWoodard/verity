import sys, json
sys.path.insert(0, "/home/jarrod/4tb/code/verity")
import netlock
netlock.install()
allow = netlock._load_allowlist()
print(json.dumps({"passed": "api.minimax.io" in allow, "detail": f"allowlist={allow}"}))
