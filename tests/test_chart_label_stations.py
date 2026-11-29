"""Persist chart label anchors without editing airport geometry or route identity."""
import copy
from pathlib import Path
import sys
import tempfile
import unittest
import xml.etree.ElementTree as ET

sys.path.insert(0,str(Path(__file__).resolve().parents[1]/'src'/'airport_canvas'))
from airport_scene import AirportScene
from chart_f8 import chart_items,taxi_label_fraction
from export14 import export


class ChartLabelStationsTests(unittest.TestCase):
    def test_anchor_persists_and_reaches_the_exporter(self):
        scene=AirportScene()
        aid=scene.create_asset('TAXIWAY','A',[[0,0],[1000,0]],auto_markings=False)
        original=copy.deepcopy(scene.assets[aid])
        original_label=next(r for r in chart_items(scene,())[0] if r['type']=='text' and r['oid']==aid)
        self.assertEqual(original_label['points'][0],[500.,0.])
        with scene.transaction('Move chart label'):
            scene.data['meta']['chart_f8']={'taxi_label_stations':{aid:{aid:.2}}}
        self.assertEqual(scene.assets[aid],original)
        with tempfile.TemporaryDirectory() as directory:
            path=Path(directory)/'label.ACP'
            scene.save(path)
            loaded=AirportScene.load(path)
            label=next(r for r in chart_items(loaded,())[0] if r['type']=='text' and r['oid']==aid)
            self.assertEqual(label['points'][0],[200.,0.])
            svg=Path(directory)/'label.svg'
            export(loaded,svg,kind='svg',mode='F8',width=1000)
            texts=[n for n in ET.parse(svg).getroot() if n.tag.endswith('text') and n.text=='A']
            self.assertEqual(len(texts),1)
            self.assertEqual(loaded.assets[aid],original)

    def test_bad_anchors_fall_back_and_valid_ones_stay_in_the_segment(self):
        part={'id':'segment','lo':.25,'hi':.75}
        for value in [None,True,'0.1',float('nan'),float('inf'),{},[]]:
            with self.subTest(value=value):
                config={'taxi_label_stations':{'asset':{'segment':value}}}
                self.assertEqual(taxi_label_fraction(config,'asset',part),.5)
        for settings in [[],None,{'asset':[]}]:
            self.assertEqual(taxi_label_fraction({'taxi_label_stations':settings},'asset',part),.5)
        self.assertEqual(taxi_label_fraction({'taxi_label_stations':{'asset':{'segment':-1}}},'asset',part),.25)
        self.assertEqual(taxi_label_fraction({'taxi_label_stations':{'asset':{'segment':2}}},'asset',part),.75)


if __name__=='__main__':unittest.main()
