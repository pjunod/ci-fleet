"""Collector-only guarded recovery commands. Mutations never retry or fall back."""
import argparse
import json
import os
from pathlib import Path
import sys
import urllib.error
import urllib.parse
import urllib.request

from . import action_protocol as wire
from .agent_actions import owner_url
from .transport import client_context,operator_post


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self,*args,**kwargs):return None


def post_once(base,body,token,*,ca_file=None):
    value=operator_post(base,'/api/recovery/start',body,token,ca_file=ca_file,maximum=65536)
    validate(value,'request')
    return value


def validate(value,kind):
    if not isinstance(value,dict):raise ValueError('collector response must be an object')
    if kind=='request':
        wire.identifier(value.get('action_id'));wire.identifier(value.get('command_id'))
        wire.text(value.get('state'),'action state',64)
        if value.get('ok') is not True or value.get('transport')!='guarded_v2':raise ValueError('incompatible action result')
    else:
        if type(value.get('schema_version')) is not int or value['schema_version']!=1:raise ValueError('incompatible recovery API')
        if kind=='resources':
            resources=value.get('resources')
            if type(resources) is not list or len(resources)>wire.MAX_RESOURCES:raise ValueError('invalid resource list')
            for resource in resources:
                if not isinstance(resource,dict):raise ValueError('invalid resource metadata')
                wire.identifier(resource.get('resource_id'));wire.text(resource.get('name'),'resource name',256)
        elif kind=='plan':
            wire.identifier(value.get('resource_id'));wire.fingerprint(value.get('plan_hash'))
            wire.integer(value.get('valid_until'),'plan validity',minimum=0)
            if type(value.get('eligible')) is not bool or type(value.get('refusals')) is not list:raise ValueError('invalid plan eligibility')
            wire.fields(value.get('precondition'),('version','hash'))
            wire.integer(value['precondition']['version'],'precondition version');wire.fingerprint(value['precondition']['hash'])
    return value


def read_metadata(base,path,*,ca_file=None,maximum=65536):
    opener=urllib.request.build_opener(urllib.request.ProxyHandler({}),NoRedirect(),urllib.request.HTTPSHandler(context=client_context(ca_file)))
    with opener.open(base.rstrip('/')+path,timeout=10) as response:raw=response.read(maximum+1)
    if len(raw)>maximum:raise ValueError('collector response exceeds bound')
    return raw.decode()


def main(argv,load_config,fetch=None):
    parser=argparse.ArgumentParser(prog='ci-fleet recovery')
    commands=parser.add_subparsers(dest='command',required=True)
    commands.add_parser('resources')
    plan=commands.add_parser('plan');plan.add_argument('resource_id')
    start=commands.add_parser('start');start.add_argument('--plan-file',required=True)
    start.add_argument('--request-id',required=True);start.add_argument('--reason',required=True)
    start.add_argument('--confirm-plan-hash',required=True)
    lookup=commands.add_parser('request');lookup.add_argument('resource_id');lookup.add_argument('request_id');lookup.add_argument('--actor',required=True)
    args=parser.parse_args(argv)
    try:
        config=load_config();base=config['collector']
        if args.command=='start':
            # Review file is bounded before parsing; no implicit refresh/review.
            with open(args.plan_file,'rb') as source:raw=source.read(32769)
            if len(raw)>32768:raise ValueError('plan file exceeds bound')
            plan=validate(json.loads(raw),'plan')
            if plan.get('schema_version')!=1 or plan.get('eligible') is not True:raise ValueError('reviewed plan is incompatible or ineligible')
            if wire.fingerprint(args.confirm_plan_hash)!=plan['plan_hash']:raise ValueError('confirmation differs from reviewed plan')
            token=os.environ.get('FORGEJO_TOKEN')
            if not token and config.get('token_file'):
                with open(os.path.expanduser(config['token_file'])) as source:token=source.read(1025).strip()
            if not token or len(token)>1024:raise ValueError('operator token is unavailable or invalid')
            body={k:plan[k] for k in ('resource_id','plan_hash','precondition','valid_until')}
            body.update(request_id=wire.text(args.request_id,'request ID',128),reason=wire.text(args.reason,'reason'),authorization_seconds=15)
            try:
                options={'ca_file':config['collector_ca_file']} if config.get('collector_ca_file') else {}
                value=validate(post_once(base,body,token,**options),'request')
            except urllib.error.HTTPError as error:
                try:status=error.code
                finally:error.close()
                raise ValueError('collector returned HTTP '+str(status)+'; inspect the request before another submission') from None
            except (OSError,ValueError) as error:
                raise ValueError('submission unresolved; look up request '+args.request_id+' before another submission: '+str(error)) from None
        else:
            route='/api/recovery/'+args.command
            query={}
            if args.command in ('plan','request'):query['resource_id']=wire.identifier(args.resource_id)
            if args.command=='request':query.update(request_id=wire.text(args.request_id,'request ID',128),actor=wire.label(args.actor,'actor'))
            path=route+('?' + urllib.parse.urlencode(query) if query else '')
            raw=fetch(base,path) if fetch is not None else read_metadata(base,path,ca_file=config.get('collector_ca_file'))
            if len(raw.encode())>65536:raise ValueError('collector response exceeds bound')
            value=validate(json.loads(raw),args.command)
        print(json.dumps(value,indent=2));return 0
    except (OSError,ValueError,KeyError,TypeError) as error:
        if isinstance(error,urllib.error.HTTPError):error.close()
        print(json.dumps({'available':False,'error':str(error)}));return 2
