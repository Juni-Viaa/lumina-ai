import tempfile
from pathlib import Path

# Helper sample 1-page PDF bytes with valid structure and sufficient text length (>50 chars)
SAMPLE_1PAGE_PDF_BYTES = b"""%PDF-1.4
1 0 obj
<< /Type /Catalog /Pages 2 0 R >>
endobj
2 0 obj
<< /Type /Pages /Kids [3 0 R] /Count 1 >>
endobj
3 0 obj
<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] /Contents 4 0 R /Resources << /Font << /F1 5 0 R >> >> >>
endobj
4 0 obj
<< /Length 220 >>
stream
BT
/F1 12 Tf
72 712 Td
(Ini adalah dokumen pengujian integrasi Lumina ingest pipeline. Dokumen ini berisi teks yang cukup panjang untuk memastikan ekstraksi dan chunking berjalan dengan sukses.) Tj
ET
endstream
endobj
5 0 obj
<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>
endobj
xref
0 6
0000000000 65535 f 
0000000009 00000 n 
0000000058 00000 n 
0000000115 00000 n 
0000000244 00000 n 
0000000516 00000 n 
trailer
<< /Size 6 /Root 1 0 R >>
startxref
597
%%EOF"""


def get_mock_1024d_embedding(val: float = 0.05):
    """Return a 1024-dimension unit-like vector."""
    return [val] * 1024



MEDIA_TEST_ROOT = Path(tempfile.gettempdir()) / "lumina_media_test"
