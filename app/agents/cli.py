import argparse
import asyncio
from contextlib import contextmanager
import logging
from logging.handlers import RotatingFileHandler
import os
from pathlib import Path
import socket
import sys

import yaml

from .config import AgentConfig
from .client import Agent, detect_gpus
from app.filelock import exclusive_lock


@contextmanager
def instance_lock(directory):
    directory.mkdir(parents=True,exist_ok=True,mode=0o700)
    with exclusive_lock(directory/'agent.lock',timeout=0):
        yield


def logging_setup(directory):
    directory.mkdir(parents=True,exist_ok=True,mode=0o700)
    handler=RotatingFileHandler(directory/'agent.log',maxBytes=5*1024*1024,backupCount=3,encoding='utf-8')
    logging.basicConfig(level=logging.INFO,handlers=[handler],format='%(asctime)s %(levelname)s %(message)s')
    logging.getLogger('httpx').setLevel(logging.WARNING)
    logging.getLogger('websockets').setLevel(logging.WARNING)


def main():
    parser=argparse.ArgumentParser(description='Kaka Studio persistent GPU node Agent')
    parser.add_argument('command',choices=['run','init','inspect'])
    parser.add_argument('--config',default='agent.yaml')
    parser.add_argument('--server')
    parser.add_argument('--fingerprint')
    args=parser.parse_args()
    if args.command=='init':
        if not args.fingerprint:parser.error('--fingerprint is required; copy it from the 4175 node console')
        path=Path(args.config)
        if path.exists():parser.error('Configuration already exists; refusing to overwrite')
        cfg=AgentConfig(name=socket.gethostname(),server_url=args.server,hub_fingerprint=args.fingerprint,
                        allow_insecure_lan=bool(args.server and args.server.startswith('ws:')))
        path.parent.mkdir(parents=True,exist_ok=True)
        path.write_text(yaml.safe_dump(cfg.model_dump(mode='json'),sort_keys=False,allow_unicode=True),encoding='utf-8')
        path.chmod(0o600)
        print('Agent configuration created. For mDNS ws on a trusted LAN, explicitly enable allow_insecure_lan.')
        return
    config=AgentConfig.load(args.config)
    if config.name=='my-computer':config.name=socket.gethostname()
    agent=Agent(config)
    if args.command=='inspect':
        print(yaml.safe_dump({'node_id':agent.node_id,'fingerprint':__import__('app.agents.protocol',fromlist=['fingerprint']).fingerprint(agent.public_key),
                             'name':config.name,'gpus':[g.model_dump(mode='json') for g in agent.gpus]},sort_keys=False,allow_unicode=True))
        return
    logging_setup(config.state_dir)
    try:
        with instance_lock(config.state_dir):
            asyncio.run(agent.run())
    except KeyboardInterrupt:
        pass
    except BlockingIOError:
        parser.error('An Agent is already running with this state directory')


if __name__=='__main__':main()
