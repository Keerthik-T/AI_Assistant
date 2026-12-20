from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import threading

from core.egress import EgressGate
from core.jobs import JobRunner, JobStore
from core.research import ResearchStore


def _start_ok_server():
    rss = b'<?xml version="1.0"?><rss version="2.0"><channel><title>OK</title><item><title>Good Item</title><link>http://127.0.0.1/g</link><description>Good body</description></item></channel></rss>'

    class H(BaseHTTPRequestHandler):
        def log_message(self, format, *args):
            return

        def do_GET(self):
            if self.path == "/robots.txt":
                self.send_response(404)
                self.end_headers()
                return
            self.send_response(200)
            self.send_header("Content-Type", "application/rss+xml")
            self.send_header("Content-Length", str(len(rss)))
            self.end_headers()
            self.wfile.write(rss)

    srv = ThreadingHTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv, f"http://127.0.0.1:{srv.server_address[1]}/feed.xml"


def test_a5_4_research_all_ok_partial_and_all_fail_preserves_good_digest(tmp_path):
    srv, ok_url = _start_ok_server()
    gate = EgressGate(mode="online", trusted_hosts=["127.0.0.1"])
    r_store = ResearchStore(tmp_path / "users" / "alice")
    try:
        # 1. All OK
        res_ok = r_store.run_research("topic1", [ok_url], egress=gate)
        assert res_ok["status"] == "ok"
        assert "Good Item" in r_store.get_digest("topic1")

        # 2. All fail -> status=failed, previous good digest NOT overwritten
        res_fail = r_store.run_research("topic1", ["http://127.0.0.1:1/dead"], egress=gate)
        assert res_fail["status"] == "failed"
        assert "Good Item" in r_store.get_digest("topic1")

        # 3. Some fail -> status=partial with counts
        res_part = r_store.run_research("topic1", [ok_url, "http://127.0.0.1:1/dead"], egress=gate)
        assert res_part["status"] == "partial"
        assert res_part["ok_count"] == 1
        assert res_part["error_count"] == 1
    finally:
        r_store.close()
        srv.shutdown()
        srv.server_close()

    # Worker job state: all-fail ends failed (rc != 0)
    jstore = JobStore(db_path=tmp_path / "jobs.db")
    runner = JobRunner(jstore, data_root=tmp_path)
    try:
        jid = jstore.create_job(
            kind="research",
            params={"topic": "t_fail", "sources": ["http://127.0.0.1:1/dead"]},
            grants=["risk:safe", "net:allow"],
            user_id="alice",
        )
        rc = runner.run_and_wait(jid, timeout=15.0)
        assert rc != 0
        assert jstore.get_job(jid)["state"] == "failed"
    finally:
        jstore.close()
