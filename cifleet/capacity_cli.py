"""Collector-only capacity evidence and versioned advisory plans; no provisioning."""
import argparse
import json
import os
import urllib.error
import urllib.parse

from . import action_protocol as wire
from .recovery_cli import read_metadata
from .transport import operator_post


def main(argv,load_config):
    parser=argparse.ArgumentParser(prog='ci-fleet capacity')
    commands=parser.add_subparsers(dest='command',required=True)
    status=commands.add_parser('status');status.add_argument('--section',choices=('selectors','inventory','plans','sources','declarations'),default='selectors')
    status.add_argument('--repo');status.add_argument('--after');status.add_argument('--limit',type=int,default=25)
    pool=commands.add_parser('pool');pool.add_argument('selector_key')
    plan=commands.add_parser('plan');plan.add_argument('plan_id');plan.add_argument('--version',type=int)
    request=commands.add_parser('request');request.add_argument('request_id');request.add_argument('--actor',required=True)
    create=commands.add_parser('create');create.add_argument('--request-id',required=True)
    update=commands.add_parser('update');update.add_argument('plan_id');update.add_argument('--expected-version',required=True,type=int)
    for mutation in (create,update):
        mutation.add_argument('--file',required=True);mutation.add_argument('--confirm-plan-hash',required=True)
    args=parser.parse_args(argv)
    try:
        config=load_config();base=config['collector'];ca=config.get('collector_ca_file')
        if args.command in ('create','update'):
            with open(args.file,'rb') as source:raw=source.read(32769)
            value=wire.decoded(raw,32768)
            if type(value) is not dict:raise ValueError('advisory plan must be an object')
            if wire.fingerprint(args.confirm_plan_hash)!=wire.digest(value):raise ValueError('confirmation differs from exact proposed plan')
            if args.command=='create':body={'request_id':wire.identifier(args.request_id),'plan':value};path='/api/capacity/plans'
            else:body={'expected_version':wire.integer(args.expected_version,'expected plan version'),'plan':value};path='/api/capacity/plans/'+wire.identifier(args.plan_id)
            token=os.environ.get('FORGEJO_TOKEN')
            if not token and config.get('token_file'):
                with open(os.path.expanduser(config['token_file'])) as source:token=source.read(1025).strip()
            if not token or len(token)>1024:raise ValueError('operator token unavailable or invalid')
            try:
                value=operator_post(base,path,body,token,ca_file=ca)
                if value.get('ok') is not True or type(value.get('plan')) is not dict:raise ValueError('response lacks a recorded advisory plan')
                wire.identifier(value['plan'].get('plan_id'));wire.integer(value['plan'].get('version'),'plan version')
                if value['plan'].get('executable') is not False:raise ValueError('capacity response implies unsupported execution')
                if args.command=='update' and (value['plan']['plan_id']!=args.plan_id or value['plan']['version']!=args.expected_version+1):raise ValueError('recorded update identity differs')
            except (OSError,ValueError) as error:
                if isinstance(error,urllib.error.HTTPError):error.close()
                reference='request '+args.request_id if args.command=='create' else 'plan '+args.plan_id+' version '+str(args.expected_version)
                raise ValueError('response unresolved or refused; look up '+reference+' before another submission: '+str(error)) from None
        else:
            query={}
            if args.command=='status':
                wire.integer(args.limit,'page limit',maximum=100)
                path='/api/capacity';query={'section':args.section,'limit':str(args.limit)}
                if args.repo:query['repo']=args.repo
                if args.after:query['after']=args.after
            elif args.command=='pool':path='/api/capacity/pool';query={'selector_key':wire.fingerprint(args.selector_key)}
            elif args.command=='request':path='/api/capacity/request';query={'request_id':wire.identifier(args.request_id),'actor':wire.label(args.actor,'actor')}
            else:
                path='/api/capacity/plans/'+wire.identifier(args.plan_id)
                if args.version is not None:query['version']=str(wire.integer(args.version,'plan revision'))
            value=json.loads(read_metadata(base,path+('?' + urllib.parse.urlencode(query) if query else ''),ca_file=ca,maximum=1024*1024))
            if type(value) is not dict or type(value.get('schema_version')) is not int or value['schema_version']!=1:raise ValueError('incompatible capacity metadata')
            if args.command=='status':
                if (type(value.get('items')) is not list or type(value.get('truncated')) is not bool or type(value.get('current')) is not bool
                        or type(value.get('available')) is not bool or value.get('section')!=args.section or value.get('returned')!=len(value['items'])
                        or type(value.get('total_matches')) is not int or value['total_matches']<len(value['items'])):raise ValueError('invalid bounded capacity page')
            elif args.command=='pool':
                if type(value.get('pool')) is not dict or value['pool'].get('selector_key')!=args.selector_key:raise ValueError('capacity selector identity differs')
            else:
                if type(value.get('plan')) is not dict:raise ValueError('capacity plan metadata missing')
                if args.command=='plan' and args.version is not None:
                    if value.get('plan_id')!=args.plan_id or value.get('version')!=args.version or value.get('executable') is not False:raise ValueError('plan revision identity differs')
                else:
                    wire.identifier(value['plan'].get('plan_id'));wire.integer(value['plan'].get('version'),'recorded plan version')
                    if value['plan'].get('executable') is not False:raise ValueError('advisory plan execution contract differs')
                    if args.command=='plan' and value['plan']['plan_id']!=args.plan_id:raise ValueError('plan identity differs')
        print(json.dumps(value,indent=2));return 0
    except (OSError,ValueError,KeyError,TypeError) as error:
        if isinstance(error,urllib.error.HTTPError):error.close()
        print(json.dumps({'available':False,'error':str(error)}));return 2
