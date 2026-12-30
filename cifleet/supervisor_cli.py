"""Collector-only policy review and version-fenced metadata reset; never retry."""
import argparse
import json
import os
import sys
import urllib.error

from . import action_protocol as wire
from .recovery_cli import read_metadata
from .supervisor import parse_policy
from .transport import operator_post


def main(argv,load_config):
    parser=argparse.ArgumentParser(prog='ci-fleet supervisor')
    commands=parser.add_subparsers(dest='command',required=True)
    commands.add_parser('status')
    change=commands.add_parser('policy');change.add_argument('--file',required=True)
    change.add_argument('--confirm-policy-hash',required=True);change.add_argument('--request-id',required=True)
    reset=commands.add_parser('reset');scope=reset.add_mutually_exclusive_group(required=True)
    scope.add_argument('--resource');scope.add_argument('--global',dest='global_hold',action='store_true')
    reset.add_argument('--expected-version',required=True,type=int)
    for mutation in (change,reset):
        mutation.add_argument('--expected-generation',required=True,type=int);mutation.add_argument('--reason',required=True)
    args=parser.parse_args(argv)
    try:
        config=load_config();base=config['collector'];ca=config.get('collector_ca_file')
        if args.command=='status':
            value=json.loads(read_metadata(base,'/api/supervisor',ca_file=ca,maximum=1024*1024))
            wire.fields(value,('schema_version','generation','policy','hash','actor','changed_at','reason','global_hold','global_hold_version','resources','error','live_qualification'),('change_id',))
            if type(value['schema_version']) is not int or value['schema_version']!=1:raise ValueError('incompatible supervisor schema')
            wire.integer(value['generation'],'policy generation');parse_policy(value['policy']);wire.fingerprint(value['hash'])
            if wire.digest(value['policy'])!=value['hash']:raise ValueError('incompatible policy hash')
            if type(value['resources']) is not list or len(value['resources'])>wire.MAX_RESOURCES:raise ValueError('invalid supervisor resource states')
            for resource in value['resources']:
                if type(resource) is not dict:raise ValueError('invalid supervisor resource state')
                wire.identifier(resource.get('resource_id'));wire.fingerprint(resource.get('revision'))
        else:
            body={'expected_generation':wire.integer(args.expected_generation,'expected generation'),'reason':wire.text(args.reason,'reason',512)}
            if args.command=='policy':
                with open(args.file,'rb') as source:raw=source.read(65537)
                if len(raw)>65536:raise ValueError('policy review exceeds bound')
                value=json.loads(raw)
                if type(value) is not dict:raise ValueError('policy must be an object')
                policy=parse_policy(value.get('policy',value))
                if wire.fingerprint(args.confirm_policy_hash)!=wire.digest(policy):raise ValueError('confirmation differs from proposed policy')
                body.update(policy=policy,request_id=wire.identifier(args.request_id))
            else:body.update(resource_id=None if args.global_hold else wire.identifier(args.resource),expected_version=wire.integer(args.expected_version,'expected breaker version'))
            token=os.environ.get('FORGEJO_TOKEN')
            if not token and config.get('token_file'):
                with open(os.path.expanduser(config['token_file'])) as source:token=source.read(1025).strip()
            if not token or len(token)>1024:raise ValueError('operator token unavailable or invalid')
            try:
                value=operator_post(base,'/api/supervisor/'+args.command,body,token,ca_file=ca)
                if value.get('ok') is not True:raise ValueError('operator response lacks committed result')
                wire.integer(value.get('generation'),'recorded policy generation')
                if args.command=='policy':
                    if value.get('change_id')!=body['request_id'] or value['generation']!=body['expected_generation']+1:raise ValueError('policy result identity differs')
                    wire.fingerprint(value.get('hash'))
                elif value.get('counters_preserved') is not True:raise ValueError('reset response is incompatible')
            except (OSError,ValueError) as error:
                if isinstance(error,urllib.error.HTTPError):error.close()
                raise ValueError('response uncertain or refused; inspect supervisor status/journal before another request; expected generation '+str(body['expected_generation'])+': '+str(error)) from None
        print(json.dumps(value,indent=2));return 0
    except (OSError,ValueError,KeyError,TypeError) as error:
        if isinstance(error,urllib.error.HTTPError):error.close()
        print(json.dumps({'available':False,'error':str(error)}));return 2
