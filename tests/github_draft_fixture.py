"""Missing HTTP endpoints for the original offline GitHub contract (tests only)."""
import json
import httpx


def add_draft_endpoints(patch, api):
    original = api.handle
    def handle(self, request):
        assert request.url.host == "github.invalid"
        path = request.url.path.removeprefix("/repos/qa/fargovpn")
        method = request.method
        assert path != "/actions/workflows/ci.yml/runs", "Push CI runs independently of publication"
        if path.startswith("/releases/assets/") and method == "GET":
            assert request.headers["accept"] == "application/octet-stream" and self.release["draft"]
            key = list(self.assets)[int(path.split("/")[-1]) - 1]
            self.downloads.add(key)
            return httpx.Response(200, content=self.assets[key])
        if path == "/releases/23" and method == "PATCH":
            assert len(self.assets) == 4 and self.downloads == set(self.assets)
            assert self.release["draft"] and self.release["make_latest"] == "false"
            assert json.loads(request.content) == {"draft": False, "make_latest": "true"}
            self.release.update(json.loads(request.content))
            return httpx.Response(200, json=self.release)
        if path == "/releases/latest" and method == "GET":
            assert not self.release["draft"] and self.release["make_latest"] == "true"
            return httpx.Response(200, json=self.release)
        response = original(self, request)
        if path == "/releases" and method == "POST":
            self.downloads = set()
            assert self.release["draft"] and self.release["make_latest"] == "false"
        if path == "/upload" and method == "POST":
            self.release["assets"][-1]["id"] = len(self.assets)
        if self.scenario == "app-race" and method == "DELETE":
            assert not path.startswith("/git/refs/heads/backup/")
        return response

    patch.setattr(api, "handle", handle)
