"""Missing HTTP endpoints for the original offline GitHub contract (tests only)."""
import json
import httpx


def add_draft_endpoints(patch, api):
    original = api.handle
    def handle(self, request):
        assert request.url.host == "github.invalid"
        path = request.url.path.removeprefix("/repos/qa/fargovpn")
        method = request.method
        if path == "/actions/workflows/ci.yml/runs":
            assert request.url.params["head_sha"] == self.candidate
            assert request.url.params["branch"] == "main" and request.url.params["event"] == "push"
            assert self.release["draft"] and len(self.assets) == 4
            return httpx.Response(200, json={"workflow_runs": [dict(head_branch="main", event="push",
                head_sha=self.candidate, status="completed", conclusion="success", id=21, run_attempt=1)]})
        if path == "/actions/runs/21/attempts/1/jobs":
            self.matrix_ok = True
            return httpx.Response(200, json={"jobs": [
                dict(name=f"quality (3.{n})", conclusion="success") for n in range(10,14)]})
        if path.startswith("/releases/assets/") and method == "GET":
            assert request.headers["accept"] == "application/octet-stream" and self.release["draft"]
            key = list(self.assets)[int(path.split("/")[-1]) - 1]
            self.downloads.add(key)
            return httpx.Response(200, content=self.assets[key])
        if path == "/releases/23" and method == "PATCH":
            assert self.matrix_ok and len(self.assets) == 4 and self.downloads == set(self.assets)
            assert self.release["draft"] and self.release["make_latest"] == "false"
            assert json.loads(request.content) == {"draft": False, "make_latest": "true"}
            self.release.update(json.loads(request.content))
            return httpx.Response(200, json=self.release)
        if path == "/releases/latest" and method == "GET":
            assert not self.release["draft"] and self.release["make_latest"] == "true"
            return httpx.Response(200, json=self.release)
        response = original(self, request)
        if path == "/releases" and method == "POST":
            self.matrix_ok, self.downloads = False, set()
            assert self.release["draft"] and self.release["make_latest"] == "false"
        if path == "/upload" and method == "POST":
            self.release["assets"][-1]["id"] = len(self.assets)
        if self.scenario == "app-race" and method == "DELETE":
            assert not path.startswith("/git/refs/heads/backup/")
        return response

    patch.setattr(api, "handle", handle)
