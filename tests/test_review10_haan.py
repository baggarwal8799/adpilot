import sys, asyncio
from tests.test_session import mk, heard, tool_call, drain, asked, speak, quiet, reply_audio  # noqa
import json, os


def audit():
    return [(json.loads(l).get("event"), json.loads(l).get("text")) for l in open(os.environ["AUDIT_PATH"])][-4:]


async def test_H1_haan_kar_do_split_by_reply_audio(mk):
    """'Haan, kar do.' said 9.0-9.8. The transcript streams in fragments: ' Haan,' at 10.0, AdPilot's reply audio at
    10.1 (finalises the buffer, as in test_yes_whose_transcript_arrives_after_adpilot_starts_replying_is_accepted),
    ' kar do.' at 10.3, tool call at 10.4."""
    sess, gate, clock, p = await asked(mk)
    await quiet(sess, clock, 3.5, 9.0)
    await speak(sess, clock, 9.0, 9.8)
    await quiet(sess, clock, 9.8, 10.0)
    clock.t = 10.0
    await sess._on_message(heard(" Haan,"))
    clock.t = 10.1
    await sess._on_message(reply_audio())
    clock.t = 10.3
    await sess._on_message(heard(" kar do."))
    clock.t = 10.4
    await sess._on_message(tool_call("execute_approved_action", {"proposal_id": p.id}))
    await drain(sess)
    resp = [k for k in sess.live.sent if k[0] == "tool_response"][-1][1]["function_responses"][0].response
    print("\nH1", p.state, p.lone_yes_heard, resp, audit())
    # Design (review 13): a lone "Haan," fragment is never joined with a later piece (an echo of AdPilot's own
    # re-ask could be that piece). The split, which never occurred in 100+ recorded replies, costs one re-ask.
    assert p.state != "DONE" and not [i for i in p.items if i.result == "done"]


async def test_H2_laugh_ha_ha_approves_first_time(mk):
    sess, gate, clock, p = await asked(mk)
    await quiet(sess, clock, 3.5, 9.0)
    await speak(sess, clock, 9.0, 9.5)
    clock.t = 9.6
    await sess._on_message(heard(" Ha ha."))
    await quiet(sess, clock, 9.6, 11.0)
    await sess._finalize_user()
    print("\nH2", p.state, audit())
    assert p.state != "APPROVED", "laughter 'Ha ha.' approved on first hearing (not treated as a lone haan)"
