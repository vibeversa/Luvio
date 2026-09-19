import asyncio
from typing import AsyncIterator, BinaryIO
from app.models import TranslationStats
from app.errors import (
    AuthenticationError, InvalidModelError, RateLimitError, 
    QuotaExceededError, SessionError, ConnectionError, 
    InvalidAudioError, GeminiError
)


class GeminiTranslator:
    def __init__(self, api_key: str):
        """Initialize the translator with API key."""
        self.api_key = api_key
        # We'll defer the actual Google GenAI setup to avoid requiring the dependency during import
        self.model_name = "gemini-3.5-live-translate-preview"
        self.target_language = "fa"  # Persian
    
    async def translate_stream(
        self,
        pcm_chunks: AsyncIterator[bytes],
        output_sink: BinaryIO,
    ) -> TranslationStats:
        """Translate audio stream and write output to sink."""
        stats = TranslationStats(
            chunks_sent=0,
            chunks_received=0,
            input_bytes=0,
            output_bytes=0,
            session_duration_seconds=0.0
        )
        start_time = asyncio.get_event_loop().time()
        
        # Initialize the live session
        try:
            session = await self._create_session()
        except ImportError:
            # If google-genai is not available, raise a proper error
            raise GeminiError("Google GenAI library not installed") from None
        except Exception as e:
            raise SessionError(f"Failed to create session: {e}") from e
        
        try:
            async for chunk in pcm_chunks:
                stats.chunks_sent += 1
                stats.input_bytes += len(chunk)
                
                # Send the audio chunk to the session
                translated_audio = await self._send_audio_chunk(session, chunk)
                
                if translated_audio:
                    output_sink.write(translated_audio)
                    stats.chunks_received += 1
                    stats.output_bytes += len(translated_audio)
            
            end_time = asyncio.get_event_loop().time()
            stats.session_duration_seconds = end_time - start_time
            return stats
        except Exception as e:
            # Handle different types of errors
            error_msg = str(e).lower()
            if "auth" in error_msg or "unauthenticated" in error_msg or "api key" in error_msg:
                raise AuthenticationError(str(e)) from e
            elif "model" in error_msg or "not found" in error_msg:
                raise InvalidModelError(str(e)) from e
            elif "rate" in error_msg or "quota" in error_msg:
                if "exceeded" in error_msg:
                    raise QuotaExceededError(str(e)) from e
                else:
                    raise RateLimitError(str(e)) from e
            elif "audio" in error_msg or "invalid" in error_msg:
                raise InvalidAudioError(str(e)) from e
            elif "connection" in error_msg or "timeout" in error_msg:
                raise ConnectionError(str(e)) from e
            else:
                raise GeminiError(str(e)) from e
        finally:
            # Always close the session
            await self._close_session(session)
    
    async def _create_session(self):
        """Create a new live translation session."""
        # Import here to avoid requiring the dependency during module import
        try:
            import google.generativeai as genai
        except ImportError:
            raise ImportError("google-generativeai library is required for Gemini translation")
        
        genai.configure(api_key=self.api_key)
        client = genai.GenerativeModel(self.model_name)
        
        # For live translation, we need to create a generation configuration
        config = genai.GenerationConfig(
            response_mime_type="audio/pcm",  # Raw PCM audio
        )
        
        # Start a chat session for live translation
        chat = client.start_chat()
        
        class LiveSession:
            def __init__(self, chat_session):
                self.chat = chat_session
                self.config = config
                self.closed = False
            
            async def send_audio(self, audio_data: bytes):
                """Send audio data and get translated audio."""
                try:
                    response = await self.chat.send_message_async(
                        audio_data,
                        generation_config=self.config
                    )
                    return response.candidates[0].content.parts[0].inline_data.data
                except Exception as e:
                    raise e
            
            async def close(self):
                """Close the session."""
                self.closed = True
        
        return LiveSession(chat)
    
    async def _send_audio_chunk(self, session, chunk: bytes):
        """Send an audio chunk to the session and get translated audio."""
        try:
            return await session.send_audio(chunk)
        except Exception as e:
            raise e
    
    async def _close_session(self, session):
        """Close the session."""
        if hasattr(session, 'close'):
            await session.close()
    
    async def _handle_with_retry(self, func, *args, max_attempts=3):
        """Handle a function call with retries for transient errors."""
        delays = [1, 2, 4]  # 1s, 2s, 4s
        
        for attempt in range(max_attempts):
            try:
                return await func(*args)
            except (RateLimitError, ConnectionError) as e:
                if attempt == max_attempts - 1:
                    raise e
                await asyncio.sleep(delays[attempt])
            except (AuthenticationError, InvalidModelError, QuotaExceededError, InvalidAudioError) as e:
                raise e
