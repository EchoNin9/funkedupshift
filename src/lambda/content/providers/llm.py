"""
LLM provider interface for Content Studio.

Scripts and copy are written by Claude agents on the owner's subscription
(routine JIN-17) and submitted through the machine API, so the pipeline
itself needs no LLM and NO provider ships by default: getProvider() returns
NullLLM, which never makes a network call and costs nothing. A future
provider must implement LLMProvider and be added here explicitly -- along
with its key, cost and an owner decision (no new paid service silently).
"""


class LLMProvider:
    name = "base"

    def isConfigured(self):
        raise NotImplementedError

    def complete(self, prompt, maxTokens=1024):
        """Return generated text for `prompt`."""
        raise NotImplementedError


class NullLLM(LLMProvider):
    name = "none"

    def isConfigured(self):
        return False

    def complete(self, prompt, maxTokens=1024):
        return None


def getProvider():
    return NullLLM()
