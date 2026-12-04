"""The Assignment Desk brain, phase 1 (Samvadia_Brain_Phase1_Prompt.md).

    config.py       beats, urgency, sensitivity triggers and the slug rule, from brain_config.json (desk-owned)
    rule_tagger.py  district (+ town, confidence), story format and a breaking hint, without a model
    prompt.py       the prompt, the JSON contract, parse_output and validate_output; PROMPT_VERSION
    llm_client.py   one call to llama-server: timeout, one retry, every call saved to ai_runs, never blocks the desk
    serving.py      which adapter to use: the champion only when it was trained on the current PROMPT_VERSION
    retrieval.py    layer 3 (past examples): returns [] while its switch is off
    service.py      suggest(db, item, desk="assignment"): the one entry point the worker calls

Rules: reporter and district are facts from the rules and the desk; the model never sets them. Story text is untrusted
input. Every switch (BRAIN_ASSIST_ENABLED, ...) is off by default, so nothing here changes the desk until it is turned
on. No model is loaded in tests: they use a mock llama-server.
"""


class NotEnabled(RuntimeError):
    """A desk or layer that is not switched on (e.g. desk="editorial")."""


DESKS = ("assignment",)
