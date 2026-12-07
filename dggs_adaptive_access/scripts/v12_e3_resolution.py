"""E3 representative H3 resolution experiment at fixed 512 block."""
from __future__ import annotations
import copy, json
from pathlib import Path
import yaml
from dggs_aa.core import load_config, load_assets_csv, read_json, sha256_json
from dggs_aa.grid import build_mapping, load_mapping, save_mapping
from dggs_aa.queries import build_queries, annotate_query_blocks, save_queries

def main():
    root=Path(__file__).resolve().parents[1]
    cfg=load_config(root/'configs/pilot.yaml'); assets=load_assets_csv(root/'data/inventory/assets.csv')
    aoi=read_json(root/cfg['data']['aoi_file'])
    for res in (6,7,8):
        rows=build_mapping(cfg,assets,aoi=aoi,res=res)
        gd=Path(f'data/v12_e3/res{res}'); gd.mkdir(parents=True,exist_ok=True)
        save_mapping(gd/f'mapping_r{res}.csv',rows)
        rows_q=load_mapping(gd/f'mapping_r{res}.csv')
        qcfg=copy.deepcopy(cfg); qcfg.pop('_root',None); qcfg.pop('_config_path',None)
        qcfg['_root']=str(root)
        qcfg['grid']['resolution']=res
        qcfg['data']['grid_dir']=f'data/v12_e3/res{res}'
        qcfg['data']['queries_dir']=f'manifests/v12/e3_r{res}'
        qcfg['query']['scenarios']=['continuous','clustered','scattered']
        qcfg['query']['sizes']=[50,100,500]
        qcfg['query']['independent_batches']=2
        qcfg['query']['calibration_fraction']=0.5
        qcfg['execution']['methods']=['B3','B5','B6','OursV2']
        qcfg['execution']['repeats']=3
        qcfg['output']['root']=f'results/v12/e3_r{res}'
        with open(root/f'configs/v12/e3_r{res}.yaml','w') as fh:
            yaml.safe_dump(qcfg,fh,allow_unicode=True,sort_keys=False)
        qs=build_queries(qcfg,assets,rows_q)
        annotate_query_blocks(qs,assets)
        save_queries(qcfg,qs)
        print('res',res,'mapping',len(rows),'queries',len(qs),sha256_json(qs))

if __name__=='__main__': main()
