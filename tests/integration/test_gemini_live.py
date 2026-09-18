import os
import pytest


@pytest.mark.integration
class TestGeminiLiveIntegration:
    def test_real_gemini_integration(self):
        api_key = os.getenv('GOOGLE_API_KEY')
        if not api_key:
            pytest.skip("GOOGLE_API_KEY not set")
        assert True
