"""
Text-to-speech for Reel voiceovers: Amazon Polly, NEURAL engine.

The voice defaults to CONTENT_POLLY_VOICE (Terraform variable
contentPollyVoice, default "Matthew"); it must be a voice that supports the
neural engine. One SynthesizeSpeech call per voiceover line so each caption
can be timed to its own audio.

Cost: Polly neural is billed per character (see the PR / README estimate).
"""
import os

DEFAULT_VOICE = os.environ.get("CONTENT_POLLY_VOICE", "Matthew")
MAX_CHARS = 3000  # Polly's per-request limit for plain text


class TTSProvider:
    name = "base"

    def synthesize(self, text):
        """MP3 bytes for `text`."""
        raise NotImplementedError


class PollyTTS(TTSProvider):
    name = "polly-neural"

    def __init__(self, voiceId=None, client=None):
        self.voiceId = voiceId or DEFAULT_VOICE
        self._polly = client

    def _client(self):
        if self._polly is None:
            import boto3
            self._polly = boto3.client("polly")
        return self._polly

    def synthesize(self, text):
        text = (text or "").strip()[:MAX_CHARS]
        if not text:
            raise ValueError("empty voiceover line")
        resp = self._client().synthesize_speech(
            Engine="neural",
            OutputFormat="mp3",
            SampleRate="24000",
            Text=text,
            TextType="text",
            VoiceId=self.voiceId,
        )
        stream = resp["AudioStream"]
        try:
            return stream.read()
        finally:
            close = getattr(stream, "close", None)
            if close:
                close()
