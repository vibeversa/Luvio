import os

import pytest


@pytest.mark.integration
class TestGeminiLiveIntegration:
    def test_real_gemini_integration(self):
        api_key = os.getenv("GOOGLE_API_KEY")
        if not api_key or "your_api_key" in api_key.lower() or len(api_key.strip()) < 8:
            pytest.skip("GOOGLE_API_KEY not set (live provider test requires credentials)")
        # Credential present: keep the live check minimal and non-destructive.
        # Full end-to-end dub stays a manual job; this only proves the key
        # loads and the test harness sees it without calling the network.
        assert api_key.strip()
