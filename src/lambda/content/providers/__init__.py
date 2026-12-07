"""Pluggable providers for the Content Studio generate pipeline (JIN-12):
text-to-speech (Polly), b-roll (Pexels), an LLM hook (null by default) and
fal lip-sync (off by default, budget-guarded). Each sits behind a small
interface so tests inject fakes and a missing credential degrades to "not
configured" instead of crashing."""
