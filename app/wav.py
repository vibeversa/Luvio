import struct
from pathlib import Path
from typing import BinaryIO
from app.errors import OutputError


class WavWriter:
    def __init__(
        self,
        path: Path,
        sample_rate: int = 24000,
        channels: int = 1,
        sample_width: int = 2,
    ) -> None:
        """Initialize WAV writer with specified parameters."""
        if sample_rate <= 0 or channels <= 0 or sample_width <= 0:
            raise OutputError("Sample rate, channels, and sample width must be positive")
        
        if sample_width not in (1, 2, 4):
            raise OutputError("Sample width must be 1, 2, or 4 bytes")
        
        self.path = path
        self.sample_rate = sample_rate
        self.channels = channels
        self.sample_width = sample_width
        self.file: BinaryIO | None = None
        self.data_size = 0
        self.closed = False
        self.finalized = False
        
        # Open the file for writing
        self.file = open(self.path, 'wb')
        # Write placeholder header initially
        self._write_placeholder_header()
    
    def _write_placeholder_header(self) -> None:
        """Write a placeholder header that will be updated later."""
        # RIFF header - 12 bytes
        self.file.write(b'RIFF')  # Chunk ID
        self.file.write(struct.pack('<I', 0))  # Placeholder for chunk size
        self.file.write(b'WAVE')  # Format
        
        # fmt subchunk - 24 bytes
        self.file.write(b'fmt ')  # Subchunk ID
        self.file.write(struct.pack('<I', 16))  # Subchunk size (16 for PCM)
        self.file.write(struct.pack('<H', 1))  # Audio format (1 for PCM)
        self.file.write(struct.pack('<H', self.channels))  # Num channels
        self.file.write(struct.pack('<I', self.sample_rate))  # Sample rate
        self.file.write(struct.pack('<I', self.sample_rate * self.channels * self.sample_width))  # Byte rate
        self.file.write(struct.pack('<H', self.channels * self.sample_width))  # Block align
        self.file.write(struct.pack('<H', self.sample_width * 8))  # Bits per sample
        
        # data subchunk header - 8 bytes
        self.file.write(b'data')  # Subchunk ID
        self.file.write(struct.pack('<I', 0))  # Placeholder for data size
    
    def write(self, data: bytes) -> None:
        """Write audio data to the file."""
        if self.closed:
            raise OutputError("Cannot write to closed file")
        
        if self.finalized:
            raise OutputError("Cannot write after finalize")
        
        if self.file is None:
            raise OutputError("File is not open")
        
        self.file.write(data)
        self.data_size += len(data)
    
    def finalize(self) -> None:
        """Finalize the WAV file by updating the header with correct sizes."""
        if self.closed:
            raise OutputError("Cannot finalize closed file")
        
        if self.finalized:
            return  # Idempotent operation
        
        if self.file is None:
            raise OutputError("File is not open")
        
        # Update the header with the correct data size
        self.file.seek(4)  # Seek to chunk size position
        total_size = 36 + self.data_size  # 36 bytes for headers + data size
        self.file.write(struct.pack('<I', total_size))
        
        # Update the data size in the data subchunk
        self.file.seek(40)  # Seek to data size position
        self.file.write(struct.pack('<I', self.data_size))
        
        self.finalized = True
    
    def close(self) -> None:
        """Close the file handle."""
        if self.closed:
            return  # Idempotent operation
        
        if self.file is not None:
            if not self.finalized:
                self.finalize()
            self.file.close()
            self.file = None
        
        self.closed = True
