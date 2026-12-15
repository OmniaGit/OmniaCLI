"""linkcopy.follow_job: a link that does not answer for a while."""
import httpx
import pytest

from omniacli import linkcopy
from omniacli.config import LinkTarget
from omniacli.jobs import Job, JobFailed


def _client(answers):
    """A client whose /api/jobs answers come from answers in order: an
    exception raised, an int a status code, a dict a job's JSON."""
    def handler(request):
        answer = answers.pop(0)
        if isinstance(answer, Exception):
            raise answer
        if isinstance(answer, int):
            return httpx.Response(answer, text="Bad Gateway")
        return httpx.Response(200, json=answer)
    return httpx.AsyncClient(transport=httpx.MockTransport(handler), base_url="http://there.test")


async def test_a_job_there_is_followed_across_a_short_loss_of_the_link(monkeypatch):
    monkeypatch.setattr(linkcopy, "POLL_EVERY", 0.001)
    job = Job("j1", "t", [], "test")
    link = LinkTarget("office", "http://there.test", "tok")
    answers = [{"status": "running", "lines": ["one"], "next": 1},
               httpx.RemoteProtocolError("Server disconnected without sending a response."),
               502,
               {"status": "success", "lines": ["two"], "next": 2, "result": {"x": 1}}]
    async with _client(answers) as client:
        data = await linkcopy.follow_job(job, client, link, {}, "r1", "the build")
    assert data["status"] == "success" and data["result"] == {"x": 1}
    log = "\n".join(job.lines)
    assert "office: one" in log and "office: two" in log
    assert "office does not answer (" in log and log.count("does not answer") == 1
    assert "office answers again" in log


async def test_a_link_lost_too_long_fails_the_job(monkeypatch):
    monkeypatch.setattr(linkcopy, "POLL_EVERY", 0.001)
    monkeypatch.setattr(linkcopy, "LOST_FOR", 0.02)
    job = Job("j1", "t", [], "test")
    link = LinkTarget("office", "http://there.test", "tok")
    answers = [httpx.ConnectError("refused")] * 1000
    async with _client(answers) as client:
        with pytest.raises(JobFailed, match="its job r1 goes on"):
            await linkcopy.follow_job(job, client, link, {}, "r1", "the build")


async def test_a_refusal_there_fails_at_once(monkeypatch):
    monkeypatch.setattr(linkcopy, "POLL_EVERY", 0.001)
    job = Job("j1", "t", [], "test")
    link = LinkTarget("office", "http://there.test", "tok")
    async with _client([403]) as client:
        with pytest.raises(JobFailed):
            await linkcopy.follow_job(job, client, link, {}, "r1", "the build")
