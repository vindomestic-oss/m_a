"""Narration: edge-tts with the Windows certificate store (corporate proxy). usage: tts.py voice textfile out.mp3"""
import sys, asyncio, truststore
truststore.inject_into_ssl()
import edge_tts
voice, textfile, out = sys.argv[1:4]
asyncio.run(edge_tts.Communicate(open(textfile, encoding='utf-8').read(), voice).save(out))
