#!/usr/bin/env python3
# stubpve's cluster: the cluster-wide view the setup commands (storage, parent cache) use: pvesh, pvesm and systemctl
# over $STUBPVE/state.json, every call appended to $STUBPVE/calls. One script, answering by the name it was called as.
#
# State: nodes {name: online|offline|unknown (up, its pvestatd silent)}; storages (what `create /storage` made, `delete /storage/<id>`
# removes); files {node: {import|vztmpl: [names]}};
# the image storage's id is st["image_storage"] ("pvebakery"). Injected: busy {node: task id} (a download running),
# task (a task's status), avail {node: bytes}, fail [nodes whose download fails], lose [nodes whose download vanishes],
# print (a download's output), enabled / active [units] for systemctl.
import json
import os
import sys

d = os.environ["STUBPVE"]
with open(os.path.join(d, "calls"), "a") as f:
    f.write(os.path.basename(sys.argv[0]) + " " + " ".join(sys.argv[1:]) + "\n")
with open(os.path.join(d, "state.json")) as f:
    st = json.load(f)
a = sys.argv[1:]
IMG = st.get("image_storage", "pvebakery")
def out(x):
    print(json.dumps(x))
if os.path.basename(sys.argv[0]) == "systemctl":
    if a[0] == "is-enabled":
        sys.exit(0 if a[-1] in st.get("enabled", []) else 1)
    if a[0] == "is-active":
        sys.exit(0 if a[-1] in st.get("active", []) else 1)
elif os.path.basename(sys.argv[0]) == "pvesm":
    st["content"] = a[a.index("--content") + 1]
elif a[:2] == ["get", "/nodes"]:
    out([{"node": n, "status": s} for n, s in st["nodes"].items()])
elif a[:2] == ["get", "/cluster/status"]:   # corosync's view: a node whose pvestatd is silent ("unknown") is up
    out([{"type": "node", "name": n, "online": int(s != "offline")} for n, s in st["nodes"].items()])
elif a[:2] == ["get", "/storage"]:
    out(st.get("storages", []))
elif a[:2] == ["create", "/storage"]:
    opt = {a[i][2:]: a[i + 1] for i in range(2, len(a) - 1, 2)}
    st.setdefault("storages", []).append({"storage": opt["storage"], "type": opt["type"], "path": opt["path"],
                                          "content": opt["content"], "is_mountpoint": opt["is_mountpoint"],
                                          "shared": int(opt["shared"]), "args": a[2:]})
elif a[0] == "delete" and a[1].startswith("/storage/"):   # purge --storage: the entry, for the whole cluster
    sid = a[1].split("/")[2]
    if not any(e["storage"] == sid for e in st.get("storages", [])):
        print(f"storage '{sid}' does not exist", file=sys.stderr)
        sys.exit(2)
    st["storages"] = [e for e in st["storages"] if e["storage"] != sid]
elif a[:2] == ["set", "/storage/local"]:
    for e in st.get("storages", []):
        if e["storage"] == "local":
            e["content"] = a[a.index("--content") + 1]
elif a[0] == "get" and a[1].endswith("/tasks"):
    # busy: {node: the running download's worker id}, the file name as download-url and aplinfo name it
    busy = st.get("busy", {}).get(a[1].split("/")[2])
    out([{"type": "download", "status": "running", "id": busy}] if busy else [])
elif a[0] == "get" and "/tasks/" in a[1]:
    out(st.get("task", {"status": "stopped", "exitstatus": "OK"}))
elif a[0] == "get" and a[1].endswith(f"/storage/{IMG}/status"):
    out({"avail": st.get("avail", {}).get(a[1].split("/")[2], 100 * 2**30)})
elif a[0] == "get" and a[1].endswith(f"/storage/{IMG}/content"):
    node, kind = a[1].split("/")[2], a[a.index("--content") + 1]
    out([{"volid": f"{IMG}:{kind}/{x}"} for x in st["files"].get(node, {}).get(kind, [])])
elif a[0] == "create":
    node = a[1].split("/")[2]
    if node in st.get("fail", []):
        print("download failed: checksum mismatch", file=sys.stderr)
        sys.exit(255)
    kind = "import" if a[1].endswith("download-url") else "vztmpl"
    name = a[a.index("--filename") + 1] if kind == "import" else a[a.index("--template") + 1]
    if node not in st.get("lose", []):
        st["files"].setdefault(node, {}).setdefault(kind, []).append(name)
    print(st.get("print", "TASK OK"))
with open(os.path.join(d, "state.json"), "w") as f:
    json.dump(st, f)
