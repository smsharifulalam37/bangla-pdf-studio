"""Engine self-test: build a Bengali+English PDF, edit a block, verify text and render."""
import os, sys
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import pymupdf
from app.pdf_engine import PdfDocument, bengali_ratio

out_dir = sys.argv[1]
src = os.path.join(out_dir, "sample.pdf")
doc = pymupdf.open()
page = doc.new_page()
page.insert_htmlbox(pymupdf.Rect(50, 50, 550, 120), "<p style='font-size:16px'>আমার সোনার বাংলা, আমি তোমায় ভালোবাসি। চিরদিন তোমার আকাশ।</p>")
page.insert_htmlbox(pymupdf.Rect(50, 150, 550, 220), "<p style='font-size:14px'>This is an English paragraph for testing.</p>")
doc.save(src)

p = PdfDocument()
p.open(src)
blocks = p.blocks(0)
print("blocks:", [(b.text[:30], round(b.size, 1), round(bengali_ratio(b.text), 2)) for b in blocks])
bn = blocks[0]
p.replace_block(0, bn.rect, "সম্পাদিত লেখা: ক্ষমতা, স্বপ্ন, যুক্তাক্ষর ঠিক আছে। Mixed English.", bn.size, bn.color)
p.add_text(0, 50, 300, "নতুন যোগ করা লাইন — added line", 12, (0.8, 0, 0))
edited = os.path.join(out_dir, "edited.pdf")
p.save(edited)
q = PdfDocument(); q.open(edited)
print("after reopen:", [b.text for b in q.blocks(0)])
blk = q.block_at(0, 60, 70); print("click-hit:", blk.text[:20] if blk else None)
pymupdf.open(edited)[0].get_pixmap(dpi=110, clip=pymupdf.Rect(0, 0, 595, 360)).save(os.path.join(out_dir, "edited.png"))
p.undo(); print("undo ok, text:", p.page_text(0)[:40])
