"""A stand-in MLflow tracking server for end-to-end tests: the REST calls session runs make, in memory."""

import json
import re
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

PREFIX = "/api/2.0/mlflow/"


class MlflowStub:
    def __init__(self):
        self.requests: list[str] = []  # the calls, in order
        self.experiments: dict[str, str] = {}  # name -> id
        self.runs: dict[str, dict] = {}  # run id -> {"info", "tags", "metrics", "history"}
        self._lock = threading.Lock()
        stub = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_GET(self):
                url = urlparse(self.path)
                self._answer(url.path, {k: v[0] for k, v in parse_qs(url.query).items()})

            def do_POST(self):
                length = int(self.headers.get("content-length") or 0)
                self._answer(urlparse(self.path).path, json.loads(self.rfile.read(length) or b"{}"))

            def _answer(self, path: str, body: dict):
                status, reply = stub.handle(path.removeprefix(PREFIX), body)
                data = json.dumps(reply).encode()
                self.send_response(status)
                self.send_header("content-type", "application/json")
                self.send_header("content-length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

        self._server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.uri = f"http://127.0.0.1:{self._server.server_address[1]}"
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)
        self._thread.start()

    def close(self):
        self._server.shutdown()
        self._server.server_close()

    def runs_in(self, experiment: str) -> list[dict]:
        experiment_id = self.experiments.get(experiment)
        with self._lock:
            return [run for run in self.runs.values() if run["info"]["experiment_id"] == experiment_id]

    def _public(self, run: dict) -> dict:
        return {
            "info": run["info"],
            "data": {
                "tags": [{"key": k, "value": v} for k, v in run["tags"].items()],
                "metrics": [{"key": k, "value": v} for k, v in run["metrics"].items()],
            },
        }

    def handle(self, path: str, body: dict) -> tuple[int, dict]:
        with self._lock:
            self.requests.append(path)
            if path == "experiments/get-by-name":
                name = body.get("experiment_name")
                if name not in self.experiments:
                    return 404, {"error_code": "RESOURCE_DOES_NOT_EXIST"}
                return 200, {"experiment": {"experiment_id": self.experiments[name], "name": name,
                                            "lifecycle_stage": "active"}}
            if path == "experiments/create":
                self.experiments[body["name"]] = str(len(self.experiments) + 1)
                return 200, {"experiment_id": self.experiments[body["name"]]}
            if path == "runs/create":
                run_id = f"run{len(self.runs) + 1}"
                self.runs[run_id] = {
                    "info": {"run_id": run_id, "experiment_id": body["experiment_id"], "run_name": body["run_name"],
                             "start_time": body["start_time"], "status": "RUNNING"},
                    "tags": {t["key"]: t["value"] for t in body.get("tags", [])},
                    "metrics": {},
                    "history": {},
                }
                return 200, {"run": self._public(self.runs[run_id])}
            run = self.runs.get(body.get("run_id", ""))
            if path == "runs/log-batch" and run:
                assert len(body.get("metrics", [])) + len(body.get("tags", [])) <= 1000  # MLflow's limit.
                run["metrics"].update({m["key"]: m["value"] for m in body.get("metrics", [])})
                for metric in body.get("metrics", []):
                    run["history"].setdefault(metric["key"], []).append(metric)
                run["tags"].update({t["key"]: t["value"] for t in body.get("tags", [])})
                return 200, {}
            if path == "runs/update" and run:
                run["info"]["status"] = body.get("status", run["info"]["status"])
                if "run_name" in body:
                    run["info"]["run_name"] = body["run_name"]
                if "end_time" in body:
                    run["info"]["end_time"] = body["end_time"]
                return 200, {}
            if path == "runs/get" and run:
                return 200, {"run": self._public(run)}
            if path == "metrics/get-history" and run:
                return 200, {"metrics": run["history"].get(body["metric_key"], [])}
            if path == "runs/search":
                match = re.fullmatch(r"tags\.session_id = '([^']*)'", body.get("filter", ""))
                found = [
                    self._public(r) for r in self.runs.values()
                    if r["info"]["experiment_id"] in body.get("experiment_ids", [])
                    and (match is None or r["tags"].get("session_id") == match.group(1))
                ]
                start = int(body.get("page_token") or 0)
                end = start + body.get("max_results", 1000)
                return 200, {"runs": found[start:end], **({"next_page_token": str(end)} if end < len(found) else {})}
            return 404, {"error_code": "ENDPOINT_NOT_FOUND"}
