from pathlib import Path
import struct
import tempfile
import unittest

from world_catalog import policy,smk_header


class CatalogTests(unittest.TestCase):
    def test_motion_and_held_roles_are_evidence_based(self):
        self.assertEqual(policy([dict(field='left')],set())[0],'navigation_motion')
        self.assertEqual(policy([dict(field='fileHash')],set())[0],'navigation_hold')
        self.assertEqual(policy([],{'cinematic'})[1],'separate_stateful_review')
        self.assertEqual(policy([],set())[1],'visual_review_required')

    def test_header_not_assumed_decoder_output(self):
        with tempfile.TemporaryDirectory(dir='/tmp/kilo') as tmp:
            path=Path(tmp)/'original.smk'
            path.write_bytes(b'SMK2'+struct.pack('<IIIiI',320,120,40,-6666,4))
            header=smk_header(path)
            self.assertEqual(header['storedHeight'],120)
            self.assertEqual(header['headerFrames'],40)
            self.assertNotIn('decodedHeight',header)
            path.write_bytes(b'not a smacker original')
            with self.assertRaises(ValueError):
                smk_header(path)


if __name__=='__main__':
    unittest.main()
