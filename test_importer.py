"""Автономные тесты на вымышленных аккаунтах и карточках. Сеть не нужна."""
import contextlib
import csv
from dataclasses import replace
import io
import json
import os
from pathlib import Path
import tempfile
import threading
import unittest
from unittest.mock import patch
from urllib.parse import urlsplit

import kinopoisk_imdb as app


def tree(title,rows):
    root={'nodeId':'0','role':{'value':'RootWebArea'},'name':{'value':title},'childIds':[]}
    out=[root]
    for i,(role,text,*opts) in enumerate(rows,1):
        props=opts[0] if opts else {}
        n={'nodeId':str(i),'parentId':'0','role':{'value':role},'name':{'value':text},
           'backendDOMNodeId':i,'properties':[{'name':k,'value':{'value':v}} for k,v in props.items()]}
        root['childIds'].append(str(i))
        out.append(n)
    return out


FILM=app.Entry('101','Тестовый фильм','2021',app.FILM,10)
SERIES=app.Entry('102','Тестовый сериал','2022',app.SHOW,1)
SEEN=app.Entry('103','Без оценки','2023',app.FILM)
DATA=[FILM,SERIES,SEEN]
INDEX={x.kp:('tt'+x.kp.zfill(7),'') for x in DATA}


def fixture_library(home,rows=DATA,watched=('101','102','103')):
    lib=app.Library('1','2026-01-01 10:00:00',tuple(reversed(rows)),frozenset(watched),
                    tuple(replace(x,score=None) for x in reversed(DATA)))
    lib.save(home)
    return lib


def library(source,entries,total=None,more=False):
    links=[[source.url,'Все\n'+str(len(entries) if total is None else total)+'\xa0фильмов','',None]]
    for x in entries:
        links.extend([[x.url,'',x.title+'. '+x.year+', жанр',str(x.score or '')],
                      [x.url,x.title+'\n'+x.year+', жанр','',None]])
    if more:
        links.append([source.url+'?page=2','','',None])
    return dict(heading=app.SOURCE_NAME[source.mode],page='Профиль',links=links)


class Stub:
    closed=False
    target='stub'

    def __init__(self):
        self.active='about:blank'
        self.uid='p.synthetic'
        self.label='Example'
        self.privacy='Private'
        self.writes=[]
        self.rated={}
        self.listed=set()
        self.form=False
        self.selected=None
        self.redirect=False
        self.lost=False
        self.wrong=False
        self.pages_data=None
        self.results=[]
        self.block=False
        self.catalog={INDEX[e.kp][0]:e for e in DATA}

    def pages(self):
        return [{'url':self.active,'targetId':self.target}]

    def go(self,url):
        self.form=False
        self.selected=None
        if url==app.MY_WL:
            url=f'{app.SITE}/user/{self.uid}/watchlist/'
        if self.redirect and '/title/' in url:
            url=app.SITE+'/title/tt9999999/'
        self.active=url

    def url(self):
        return self.active

    def cmd(self,method,**kwargs):
        if method=='Runtime.evaluate':
            expr=kwargs['expression']
            if expr==app.ACCOUNT_VIEW:
                v={'name':self.label,'links':[f'{app.SITE}/user/{self.uid}/watchlist/']}
            elif expr==app.KP_ACCOUNT:
                v={'links':[app.KP_SITE+'/user/1/'],'header':True,'guest':False}
            elif expr==app.KP_VIEW:
                source=app.Source('1','ratings' if 'voted-watched' in self.active else 'watchlist')
                v=(self.pages_data or {1:library(source,DATA)})[source.page(self.active)]
            elif expr==app.KP_ORIGINAL:
                v=[FILM.title+' (2021)','Test Film']
            elif expr==app.AKA_VIEW:
                assert self.active.endswith('/releaseinfo/')
                v=getattr(self,'akas',[])
            elif expr==app.SEARCH_VIEW:
                v={'rows':self.results,'empty':not self.results}
            else:
                raise AssertionError('unexpected expression')
            return {'result':{'value':v}}
        if method=='DOM.getDocument':
            return {'root':{'nodeId':1}}
        if method=='DOM.querySelectorAll':
            assert 'hero-media__poster' in kwargs['selector']
            return {'nodeIds':[6]}
        if method=='DOM.describeNode':
            return {'node':{'backendNodeId':kwargs['nodeId']}}
        raise AssertionError(method)

    def current(self):
        return self.catalog[urlsplit(self.active).path.split('/')[2]]

    def tree(self):
        if self.block:
            return tree('Robot Check',[])
        base=[('button','Toggle account menu'),('StaticText',self.label)]
        if '/user/' in self.active:
            name='Your Watchlist' if '/watchlist/' in self.active else 'Your ratings history'
            return tree(name,base+[('heading',name,{'level':1}),('button',self.privacy)])
        x=self.current()
        root=x.title+' ('+('TV Series ' if x.kind==app.SHOW else '')+x.year+') - IMDb'
        if self.form:
            return tree(root,[('dialog','Rate'),('button','Close Prompt'),('StaticText',str(self.selected or '?')),
                       ('heading','RATE THIS',{'level':2}),('StaticText',x.title)]+
                       [('button','Rate '+str(i)) for i in range(1,11)]+
                       [('button','Rate',{'disabled':not self.selected})])
        score=self.rated.get(x.kp)
        return tree(root,base+[('heading',x.title,{'level':1}),('StaticText','Your rating'),
                    ('button','Your rating: '+str(score) if score else 'Rate '+x.title),
                    ('button','In Watchlist' if x.kp in self.listed else 'Add to Watchlist'),
                    ('heading','More like this',{'level':2}),('button','Add to Watchlist')])

    def activate(self,node,**kwargs):
        x=self.current()
        text=app.name(node)
        if text=='Add to Watchlist':
            assert node['backendDOMNodeId']==6 and x.kp not in self.listed
            self.listed.add(x.kp)
        elif text=='Rate '+x.title:
            assert x.kp not in self.rated
            self.form=True
            return node['backendDOMNodeId']
        elif self.form and text.startswith('Rate '):
            self.selected=5 if self.wrong else int(text[5:])
            return node['backendDOMNodeId']
        elif self.form and text=='Rate':
            assert self.selected==x.score and x.kp not in self.rated
            self.rated[x.kp]=self.selected
            self.form=False
        else:
            raise AssertionError(text)
        self.writes.append((x.kp,text))
        if self.lost:
            raise app.BrowserError('interrupted')
        return node['backendDOMNodeId']


class Cases(unittest.TestCase):
    def setUp(self):
        tmp=tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path=Path(tmp.name)
        self.b=Stub()
        self.r=app.Source('1','ratings')
        fixture_library(self.path)
        self.w=app.Source('1','watchlist')
        self.out=io.StringIO()
        cm=contextlib.redirect_stdout(self.out)
        cm.__enter__()
        self.addCleanup(cm.__exit__,None,None,None)

    def collect(self,source):
        return source.collect(self.b,stop=lambda:False,sleep=lambda _:None)

    def make(self,src,audit=False):
        entries=self.collect(src)
        site=app.ImportSite(self.b,src.mode,audit=audit,sleep=lambda _:None,ask=lambda q:'back')
        uid=site.verify()
        folder=app.report_path(self.path,src,uid,audit)
        return site,app.Report(folder,entries,src.mode)

    def test_commands(self):
        for action in app.ACTIONS:
            command=app.parse_command([action.upper()])
            self.assertEqual(command.audit,action.startswith('check-'))
            self.assertEqual(command.mode,'ratings' if action=='clear-watched' else action.split('-')[1])
        self.assertEqual(app.parse_command('import-ratings --limit 3 --rescan'.split()).limit,3)

    def test_bad_arguments(self):
        for s in ['profile ../folder','import-unknown','erase','check-watchlist --limit 1','import-ratings --limit 0']:
            with self.assertRaises(app.Halt):
                app.parse_command(s.split())

    def test_source_discovery(self):
        self.assertEqual(app.detect_source(
            app.KP_SITE+'/',{'links':[app.KP_SITE+'/user/2/']}),'2')
        self.assertEqual(app.detect_source(self.r.url,dict(header=True,profile=True,own=True)),'1')
        for view in [{'guest':True},{'foreign':True},{'links':[app.KP_SITE+'/user/2/']},
                     dict(header=True,profile=True),{}]:
            with self.assertRaises(app.Halt):
                app.detect_source(self.r.url,view)

    def test_separate_profiles(self):
        paths={app.report_path(self.path,app.Source(k,mode),uid,audit)
               for k in ('1','2') for uid in ('p.test_one','ur123')
               for mode in ('ratings','watchlist','watched') for audit in (True,False)}
        self.assertEqual(len(paths),24)

    def test_urls(self):
        for bad in [self.w.url,self.r.url+'?b=films',self.r.url.replace('user/1','user/2'),
                    self.r.url.replace('.ru','.ru.invalid')]:
            self.assertIsNone(self.r.page(bad))
        self.assertIsNone(app.imdb_owner('https://www.imdb.com.example/user/ur1/watchlist/','watchlist'))
        self.assertEqual(app.imdb_owner(app.SITE+'/pt-br/user/ur123/watchlist/?ref_=x','watchlist'),'ur123')

    def test_pagination_and_scores(self):
        self.b.pages_data={1:library(self.r,[FILM,SEEN],3,True),2:library(self.r,[SERIES],3)}
        self.assertEqual(self.collect(self.r),[SERIES,FILM])
        self.b.pages_data=None
        self.assertEqual(self.collect(self.w),[replace(x,score=None) for x in reversed(DATA)])

    def test_bad_marks(self):
        for v in ['11','0','7.5','2021','10/10',None]:
            view=library(self.r,[FILM])
            view['links'][1][3]=v
            with self.assertRaises(app.NotReady):
                self.r.parse(view,1)

    def test_incomplete_or_repeated_page(self):
        for pages in [{1:library(self.r,[FILM],2)},{1:library(self.r,[FILM],2,True),2:library(self.r,[FILM],2)}]:
            self.b.pages_data=pages
            with self.assertRaises(app.Halt):
                self.collect(self.r)

    def test_empty_scores(self):
        self.b.pages_data={1:library(self.r,[SEEN])}
        self.assertEqual(self.collect(self.r),[])

    def test_ratings(self):
        site,rep=self.make(self.r)
        self.assertTrue(app.transfer(site,rep,INDEX))
        self.assertEqual(self.b.rated,{'101':10,'102':1})
        self.assertFalse(self.b.listed)

    def test_conflicts(self):
        self.b.rated={'101':8,'102':1}
        site,rep=self.make(self.r)
        app.transfer(site,rep,INDEX)
        self.assertEqual(rep.results['101'][0],'расхождение')
        self.assertEqual(rep.results['102'][0],'совпадает')
        self.assertFalse(self.b.writes)

    def test_wrong_score(self):
        site,rep=self.make(self.r)
        self.b.wrong=True
        with self.assertRaises(app.Halt):
            app.transfer(site,rep,INDEX)
        self.assertFalse(self.b.writes)

    def test_watchlist(self):
        self.b.listed.add('101')
        site,rep=self.make(self.w)
        app.transfer(site,rep,INDEX)
        self.assertEqual(len(self.b.writes),2)
        self.assertFalse(self.b.rated)
        self.assertEqual(rep.results['101'][0],'уже в списке')

    def test_audit_never_writes(self):
        for src in [self.r,self.w]:
            site,rep=self.make(src,True)
            app.transfer(site,rep,INDEX)
            self.assertTrue(all(v[0]=='можно добавить' for v in rep.results.values()))
        self.assertFalse(self.b.writes)

    def test_slow_card_is_reloaded_once_in_both_modes(self):
        for src in (self.r,self.w):
            site,rep=self.make(src,True)
            x=rep.items[0]
            ready=self.b.tree
            pending=tree('Loading',[('button','Toggle account menu')])
            frames=iter([pending,None])
            with patch.object(self.b,'tree',side_effect=lambda:next(frames) or ready()),\
                    patch.object(self.b,'go',wraps=self.b.go) as go,\
                    patch.object(app.time,'monotonic',side_effect=[0,24,25]):
                self.assertEqual(site.process(x,INDEX,True)[0],'можно добавить')
            self.assertEqual(go.call_count,2)
            self.assertEqual(go.call_args_list[0],go.call_args_list[1])
        self.assertFalse(self.b.writes)

    def test_challenge_and_account_change_are_not_card_timeouts(self):
        site,rep=self.make(self.r,True)
        x=rep.items[0]
        self.b.block=True
        with patch.object(self.b,'go',wraps=self.b.go) as go,self.assertRaisesRegex(app.Halt,'ограничил'):
            site.process(x,INDEX,True)
        self.assertEqual(go.call_count,1)
        self.b.block=False
        self.b.uid='ur77'
        with patch.object(self.b,'tree',return_value=tree('Loading',[('button','Toggle account menu')])),\
                patch.object(app.time,'monotonic',side_effect=[0,24]),self.assertRaisesRegex(app.Halt,'профиль'):
            site.process(x,INDEX,True)
        self.assertFalse(self.b.writes)

    def test_resume_check_then_refresh_completed_check(self):
        collect=app.Source.collect
        cls=app.ImportSite
        for source in (self.r,self.w):
            site,rep=self.make(source,True)
            ordered=rep.items
            partial=app.Report(rep.folder,ordered,source.mode,index=INDEX)
            partial.results[ordered[0].kp]=('можно добавить',INDEX[ordered[0].kp][0],ordered[0].title)
            partial.results[ordered[1].kp]=('не подтверждено','','обрыв')
            partial.save()
            calls=[]
            def fast(b,mode,**kw):
                real=cls(b,mode,**kw,sleep=lambda _:None)
                process=real.process
                def track(x,*args):
                    calls.append(x)
                    return process(x,*args)
                real.process=track
                return real
            with patch.object(app,'prompt',return_value='ready'),patch.object(app,'ImportSite',fast),\
                    patch.object(app.Source,'collect',lambda src,b:collect(src,b,sleep=lambda _:None)),\
                    patch.object(app,'make_index',return_value=INDEX):
                cmd=app.Command('check-'+source.mode)
                self.assertEqual(app.start_transfer(self.b,self.path,cmd),0)
                self.assertEqual(calls,ordered[1:])
                calls.clear()
                self.assertEqual(app.start_transfer(self.b,self.path,cmd),0)
                self.assertEqual(calls,ordered)
                calls.clear()
                partial.save()
                self.assertEqual(app.start_transfer(self.b,self.path,replace(cmd,rescan=True)),0)
                self.assertEqual(calls,ordered)
        self.assertFalse(self.b.writes)

    def test_resume_and_changed_score(self):
        site,rep=self.make(self.r)
        app.transfer(site,rep,INDEX,limit=1)
        self.assertEqual(len(self.b.writes),1)
        site,rep=self.make(self.r)
        rep.restore({})
        self.assertEqual(len(rep.results),1)
        app.transfer(site,rep,INDEX)
        self.assertEqual(len(self.b.writes),2)
        rep=app.Report(rep.folder,[replace(FILM,score=8),SERIES],'ratings')
        rep.restore({})
        self.assertEqual(set(rep.results),{'102'})

    def test_response_lost(self):
        for src in (self.w,self.r):
            self.b.lost=True
            site,rep=self.make(src)
            with self.assertRaises(app.BrowserError):
                app.transfer(site,rep,INDEX)
            self.b.lost=False
            site,rep=self.make(src)
            rep.restore({})
            app.transfer(site,rep,INDEX)
        self.assertEqual(len(self.b.writes),5)

    def test_other_account(self):
        site,rep=self.make(self.w)
        self.b.uid='ur222'
        with self.assertRaises(app.Halt):
            app.transfer(site,rep,INDEX)
        with self.assertRaises(app.Halt):
            site.verify()
        self.assertFalse(self.b.writes)

    def test_compact_header_rechecks_and_restores_target(self):
        site,_=self.make(self.w)
        self.b.session='main'
        self.b.go(app.SITE+'/title/tt0000101/')
        before=self.b.url()
        def call(method,data):
            if method=='Target.createTarget':
                self.assertTrue(data['background'])
                return {'targetId':'other'}
            self.assertEqual((method,data),('Target.closeTarget',{'targetId':'other'}))
            self.b.active=before
        def attach(target):
            self.b.target=target
            self.b.session='tmp'
            self.b.go(app.MY_WL)
        self.b.call=call
        self.b.attach=attach
        site.verify_in_background()
        self.b.uid='ur222'
        with self.assertRaises(app.Halt):
            site.verify_in_background()
        self.assertEqual((self.b.session,self.b.target,self.b.url()),('main','stub',before))

    def test_end_to_end_both_modes(self):
        for action in ('import-ratings','import-watchlist'):
            cmd=app.parse_command([action,'--no-catalog'])
            for k,(mid,_) in INDEX.items():
                app.set_match(self.path,k,mid)
            original=app.ImportSite
            fast=lambda b,mode,**kw:original(b,mode,**kw,sleep=lambda _:None)
            collect=app.Source.collect
            with patch.object(app,'prompt',return_value='ready'),patch.object(app,'ImportSite',fast),\
                 patch.object(app.Source,'collect',lambda owner,b:collect(owner,b,sleep=lambda _:None)):
                self.assertEqual(app.start_transfer(self.b,self.path,cmd),0)
                self.assertEqual(app.start_transfer(self.b,self.path,cmd),0)
        self.assertEqual(len(self.b.writes),5)
        self.assertEqual(self.b.rated,{'101':10,'102':1})
        self.assertEqual(self.b.listed,{'101','102','103'})

    def test_import_uses_preview_id_but_honors_live_state(self):
        cls=app.ImportSite
        read=app.Source.collect
        for src in (self.r,self.w):
            entries=self.collect(src)
            preview=app.Report(app.report_path(self.path,src,self.b.uid,True),entries,src.mode,index={})
            preview.results={x.kp:('можно добавить',INDEX[x.kp][0],x.title) for x in entries}
            preview.save()
            self.b.rated[FILM.kp]=6
            self.b.listed.add(FILM.kp)
            with patch.object(app,'prompt',return_value='ready'),\
                    patch.object(cls,'search',side_effect=AssertionError),\
                    patch.object(app,'ImportSite',lambda b,mode,**kw:cls(b,mode,**kw,sleep=lambda _:None)),\
                    patch.object(app.Source,'collect',lambda owner,b:read(owner,b,sleep=lambda _:None)),\
                    patch.object(app,'public_ids',side_effect=AssertionError):
                app.start_transfer(self.b,self.path,app.Command('import-'+src.mode))
        self.assertEqual(self.b.rated[FILM.kp],6)
        self.assertFalse(any(k==FILM.kp for k,_ in self.b.writes))
        self.assertEqual(len(self.b.writes),3)

    def test_prompt_only_explicit_start(self):
        answers=iter(['','yes','ready','start'])
        self.assertEqual(app.prompt('>',('start',),lambda _:next(answers)),'start')
        with self.assertRaises(app.Cancelled):
            app.prompt('>',('start',),lambda _:'back')

    def test_search_no_catalog(self):
        site,_=self.make(self.r)
        self.b.results=[[app.SITE+'/title/tt0000101/','Test Film','2021']]
        mid,titles,direct=site.resolve(FILM,{})
        self.assertEqual(mid,'tt0000101')
        self.assertIn('Test Film',titles)
        self.assertFalse(direct)

    def test_same_id_but_different_year_rejected(self):
        site,_=self.make(self.w)
        row=replace(FILM,year='2016',score=None)
        with self.assertRaises(app.Review):
            site.process(row,INDEX,False)
        self.assertFalse(self.b.writes)

    def test_local_matches_are_isolated(self):
        app.set_match(self.path/'first','101','tt0000001')
        self.assertEqual(app.read_matches(self.path/'second'),{})
        self.assertFalse((self.path/'second').exists())

    def test_public_and_unknown_privacy(self):
        for mode in [self.r,self.w]:
            self.b.privacy='Public'
            with self.assertRaises(app.Halt):
                self.make(mode)
            self.b.privacy='Unknown'
            with self.assertRaises(app.Cancelled):
                self.make(mode)

    def test_challenge(self):
        self.b.block=True
        with self.assertRaises(app.Halt):
            self.make(self.r)
        self.assertFalse(self.b.writes)

    def test_wrong_title_address(self):
        site,rep=self.make(self.r)
        self.b.redirect=True
        app.transfer(site,rep,INDEX)
        self.assertTrue(all(s[0]=='проверить' for s in rep.results.values()))
        self.assertFalse(self.b.writes)

    def test_catalog_ambiguity(self):
        self.assertEqual(app.decode_ids(b'kp,imdb\n1,tt0000001\n1,tt0000002\n2,tt0000003\n'),{'2':'tt0000003'})
        site,rep=self.make(self.r)
        self.b.results=[[app.SITE+'/title/tt0000001/','Test Film','2021'],
                        [app.SITE+'/title/tt0000002/','Test Film','2021']]
        with self.assertRaises(app.Review):
            site.resolve(FILM,{})

    def test_search_tv(self):
        rows=[[app.SITE+'/title/tt0000001/',SERIES.title,'2022TV-14TV Mini Series'],
              [app.SITE+'/title/tt0000002/',SERIES.title,'2022TVideo Game']]
        self.assertEqual(set(app.search_matches(rows,SERIES,[SERIES.title])),{'tt0000001'})

    def test_match_command(self):
        app.set_match(self.path,'101','tt0000001')
        self.assertEqual(app.read_matches(self.path),{'101':'tt0000001'})
        app.set_match(self.path,'101','clear')
        self.assertEqual(app.read_matches(self.path),{})
        with self.assertRaises(app.Halt):
            app.set_match(self.path,'101','https://invalid.example')

    def test_menu(self):
        with patch('builtins.input',side_effect=['profile second','help','reports','exit']):
            self.assertEqual(app.main([]),0)
        self.assertIn('profile-second',self.out.getvalue())


class MatchingTests(unittest.TestCase):
    def setUp(self):
        tmp=tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path=Path(tmp.name)
        self.b=Stub()
        self.site=app.ImportSite(self.b,'ratings',audit=True,sleep=lambda _:None)
        self.site.verify()
        self.mid=INDEX[FILM.kp][0]
        self.url=f'{app.SITE}/title/{self.mid}/'
        self.link=(FILM.kp,FILM.title,FILM.year,FILM.kind,self.mid,'International Title')

    def test_one_year_both_directions_requires_confirmed_name(self):
        for year in ('2020','2022'):
            self.b.catalog[self.mid]=replace(FILM,title='Test Film',year=year)
            self.b.results=[[self.url,'Test Film',f'({year}) · 2h 4m']]
            self.assertEqual(self.site.process(FILM,{},True),('можно добавить',self.mid,'Test Film'))
            with self.assertRaises(app.MatchMiss):
                self.site.process(FILM,{},True,strict=True)
            with self.assertRaises(app.MatchMiss):
                self.site.process(FILM,INDEX,True,strict=True)
        self.assertFalse(self.b.writes)

    def test_remakes_are_ambiguous_even_with_adjacent_year(self):
        self.b.results=[[self.url,'Test Film','2021'],
                        [app.SITE+'/title/tt0000123/','Test Film','2022']]
        with self.assertRaisesRegex(app.MatchMiss,'Несколько совпадений'):
            self.site.process(FILM,{},True)
        self.assertFalse(self.b.writes)

    def test_nearby_year_does_not_authorize_unrelated_title(self):
        self.b.results=[[self.url,'Unrelated','2022']]
        self.b.catalog[self.mid]=replace(FILM,title='Unrelated',year='2022')
        self.b.akas=['Another film']
        self.site.audit=False
        with self.assertRaises(app.DifferentName):
            self.site.process(FILM,{},False)
        self.assertFalse(self.b.writes)

    def test_prefer_full_original_over_unrelated_same_year(self):
        rows=[[self.url,'Test Film','2022'],
              [app.SITE+'/title/tt0000123/','Test Film: Behind the Scenes','2021']]
        self.assertEqual(app.search_matches(rows,FILM,['Test Film']),{self.mid:'Test Film'})

    def test_series_label_before_date_and_year_ranges(self):
        film=replace(SERIES,kind=app.FILM)
        for meta in ('TV Mini Series · 2022','TV Series (2022)','2022-2025','(2022–2025)'):
            rows=[[self.url,SERIES.title,meta]]
            self.assertEqual(app.search_matches(rows,SERIES,[SERIES.title]),{self.mid:SERIES.title})
            self.assertFalse(app.search_matches(rows,film,[film.title]))
        for meta in ('TV Episode · 2022','Someone born in 2022','Video Game (2022)'):
            self.assertFalse(app.search_matches([[self.url,film.title,meta]],film,[film.title]))

    def test_split_original_name_is_read_from_title_page(self):
        ns=tree('International (2022) - IMDb',[('heading','International',{'level':1}),
            ('StaticText','Original title:'),('StaticText',FILM.title),('StaticText','IMDb Rating')])
        self.assertEqual(app.verify_identity(ns,FILM,[FILM.title],False,near=True),'International')
        with self.assertRaises(app.MatchMiss):
            app.verify_identity(ns,FILM,[FILM.title],False)

    def test_localized_alias_verified_on_same_id_and_reopened(self):
        self.b.catalog[self.mid]=replace(FILM,title='International',year='2022')
        self.b.results=[[self.url,'International','2022']]
        self.b.akas=['Some title',FILM.title]
        self.assertEqual(self.site.process(FILM,{},True),('можно добавить',self.mid,'International'))
        self.assertEqual(self.b.url(),self.url)
        with patch.object(self.site,'matches_aka',side_effect=AssertionError):
            with self.assertRaises(app.MatchMiss):
                self.site.process(FILM,{},True,strict=True)

    def test_alias_does_not_override_type_or_large_date_gap(self):
        self.b.results=[[self.url,'International','2021']]
        for x in (replace(FILM,kind=app.SHOW),replace(FILM,year='2019')):
            self.b.catalog[self.mid]=replace(x,title='International')
            with patch.object(self.site,'matches_aka',side_effect=AssertionError):
                with self.assertRaises(app.MatchMiss):
                    self.site.process(FILM,{},True)
        for meta in ('2020 TV Series','2022 TV Episode','2019','2023','2021 Video Game'):
            self.assertFalse(app.search_matches([[self.url,FILM.title,meta]],FILM,[FILM.title]))

    def test_dictionary_exact_source_metadata_and_conflict(self):
        path=self.path/'title-links.csv'
        app.save_table(path,app.LINK_FIELDS,[self.link])
        for x in (replace(FILM,year='2020'),replace(FILM,kind=app.SHOW),
                  replace(FILM,title='Other'),replace(FILM,kp='999')):
            self.assertFalse(app.title_links([x],lambda _:None,path))
        idx=app.title_links([replace(FILM,score=None)],lambda _:None,path)
        self.assertEqual(idx,{FILM.kp:(self.mid,'International Title')})
        self.b.catalog[self.mid]=replace(FILM,title='International Title',year='2022')
        with patch.object(self.site,'search',side_effect=AssertionError):
            self.assertEqual(self.site.process(FILM,idx,True)[0],'можно добавить')
        self.b.catalog[self.mid]=replace(FILM,title='Unrelated')
        with self.assertRaises(app.DifferentName):
            self.site.process(FILM,idx,True)
        app.save_table(path,app.LINK_FIELDS,[self.link,(*self.link[:4],'tt0000909','Other')])
        conflict=app.title_links([FILM],lambda _:None,path)
        with self.assertRaises(app.MatchMiss):
            self.site.resolve(FILM,conflict)

    def test_dictionary_alone_cannot_authorize_cleanup_manual_override_wins(self):
        with patch.object(app,'title_links',return_value={FILM.kp:self.link[-2:]}):
            cmd=app.Command('clear-ratings',no_catalog=True)
            self.assertFalse(app.make_index(self.path,cmd,[FILM],{},{},print))
            cmd=app.Command('import-ratings',no_catalog=True)
            self.assertEqual(app.make_index(self.path,cmd,[FILM],{FILM.kp:'tt0000199'},{},print),
                             {FILM.kp:('tt0000199','')})

    @patch.object(app,'BUNDLED_IDS',None)
    def test_proxy_diagnostics_keep_origin_and_hide_proxy_data(self):
        requests=[]
        def fake(req,timeout):
            requests.append(req.full_url)
            req.set_proxy('private:secret@127.0.0.1:3128','http')
            if len(requests)==1:
                return io.BytesIO(b'<html>Unavailable</html>')
            raise app.HTTPError(req.full_url,503,'private details',{},None)
        out=[]
        with patch.object(app,'urlopen',side_effect=fake):
            self.assertEqual(app.public_ids(self.path,out.append,fast=True),{})
        log='\n'.join(out)
        self.assertIn('query.wikidata.org через прокси · вместо справочника получена HTML-страница',log)
        self.assertIn('qlever.dev через прокси · HTTP 503',log)
        self.assertIn('--no-catalog',log)
        for value in ('private','secret','127.0.0.1','3128'):
            self.assertNotIn(value,log)
        self.assertEqual([urlsplit(s).hostname for s in requests],['query.wikidata.org','qlever.dev'])

    @patch.object(app,'BUNDLED_IDS',None)
    def test_fallback_catalog_uses_only_generic_query_and_caches(self):
        raw='?kp,?imdb\n'+''.join(f'{i},tt{i:07}\n' for i in range(1,1002))
        with patch.object(app,'urlopen',side_effect=[OSError(),io.BytesIO(raw.encode('ascii'))]) as remote:
            index=app.public_ids(self.path,lambda _:None,fast=True)
            self.assertEqual(index['45'],'tt0000045')
            self.assertEqual(index,app.public_ids(self.path,lambda _:None))
            self.assertEqual(remote.call_count,2)
            req=remote.call_args.args[0]
            self.assertEqual(req.full_url,'https://qlever.dev/api/wikidata')
            self.assertIn(b'P2603',req.data)
            self.assertNotIn(FILM.kp.encode(),req.data)


class PublicCatalogTests(unittest.TestCase):
    def setUp(self):
        tmp=tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home=Path(tmp.name)
        self.file=self.home/'wikidata-film-ids.csv'
        self.lines=[]
        self.raw=('kp,imdb\n'+''.join(f'{i},tt{i:07}\n' for i in range(1,1201))).encode()
        self.index=app.decode_ids(self.raw)
        self.xml=(b"""<?xml version='1.0' encoding='UTF-8'?>
          <sparql xmlns='http://www.w3.org/2005/sparql-results#'>
          <head><variable name='kp'/><variable name='imdb'/></head><results>"""+
          b''.join(f'<result><binding name="imdb"><literal>{m}</literal></binding>'
                   f'<binding name="kp"><literal>{k}</literal></binding></result>'.encode()
                   for k,m in self.index.items())+b'</results></sparql>')
        self.json=json.dumps(dict(head=dict(vars=['imdb','kp']),results=dict(bindings=[
            dict(kp=dict(type='literal',value=k),imdb=dict(type='literal',value=m))
            for k,m in self.index.items()]))).encode()
        bundle=patch.object(app,'BUNDLED_IDS',None)
        bundle.start()
        self.addCleanup(bundle.stop)

    def test_json_xml_csv_and_tsv_same_pairs(self):
        for raw in (self.json,self.xml,self.raw,b'\xef\xbb\xbf'+self.raw,
                    self.raw.replace(b',',b'\t').replace(b'kp\timdb',b'?kp\t?imdb')):
            self.assertEqual(app.decode_ids(raw),self.index)
        self.assertEqual(app.decode_ids(b'imdb,kp\ntt0000001,102\n'),{'102':'tt0000001'})

    def test_legacy_xml_response_is_cached_as_csv_before_qlever(self):
        with patch.object(app,'urlopen',return_value=io.BytesIO(self.xml)) as remote:
            self.assertEqual(app.public_ids(self.home,self.lines.append),self.index)
            self.assertEqual(self.file.read_bytes(),self.raw)
            self.assertEqual(app.public_ids(self.home,self.lines.append),self.index)
            remote.assert_called_once()
            request=remote.call_args.args[0]
            self.assertIn('format=json',request.full_url)
            self.assertEqual(request.get_header('Accept'),'application/sparql-results+json')
            self.assertNotIn('user/',request.full_url)

    def test_update_command_is_independent_of_accounts(self):
        cmd=app.parse_command(['update-catalog'])
        self.file.write_bytes(self.raw)
        with patch.object(app,'Browser',side_effect=AssertionError),patch.object(app,'os',unittest.mock.Mock()),\
                patch.dict('sys.modules',{'msvcrt':unittest.mock.Mock()}),\
                patch.object(app,'urlopen',return_value=io.BytesIO(app.gzip.compress(self.json))) as remote,\
                contextlib.redirect_stdout(io.StringIO()):
            app.os.name='nt'
            self.assertEqual(app.perform(cmd,self.home),0)
            self.assertEqual(app.perform(app.parse_command(['catalog']),self.home),0)
            remote.assert_called_once()
        self.assertEqual(self.file.read_bytes(),self.raw)

    def test_http429_preserves_data_and_respects_both_timers(self):
        self.file.write_bytes(self.raw)
        def limited(req,timeout):
            raise app.HTTPError(req.full_url,429,'limit',{'Retry-After':'3600'},None)
        with patch.object(app,'urlopen',side_effect=limited) as remote:
            for _ in range(2):
                with self.assertRaisesRegex(app.Halt,'Обновить справочник не удалось'):
                    app.public_ids(self.home,self.lines.append,force=True)
            self.assertEqual(remote.call_count,2)
            self.assertEqual(self.file.read_bytes(),self.raw)
            self.assertEqual(app.public_ids(self.home,self.lines.append),self.index)
        self.assertTrue(any('пауза после HTTP 429' in s for s in self.lines))
        self.assertEqual(app.retry_delay('Thu, 01 Jan 1970 01:00:00 GMT',0),3601)
        self.assertEqual(app.retry_delay(None,0),1800)

    def test_rejects_malformed_and_unsafe_responses(self):
        for raw in (self.xml[:-24],self.json[:-3],b'<html>Access denied</html>',
                    b'<?xml version="1.0"?><!DOCTYPE a><sparql/>',
                    b'{"head":{"vars":["x"]},"results":{"bindings":[]}}'):
            with self.assertRaises(ValueError):
                app.decode_ids(raw)
        with patch.object(app,'CATALOG_BYTES',100):
            with self.assertRaisesRegex(ValueError,'Слишком большой файл'):
                app.read_catalog_response(io.BytesIO(app.gzip.compress(b'X'*1000)))

    def test_partial_refresh_cannot_replace_known_good_copy(self):
        self.file.write_bytes(self.raw)
        incomplete=b'\n'.join(self.raw.splitlines()[:1001])
        with patch.object(app,'urlopen',side_effect=[io.BytesIO(incomplete),io.BytesIO(self.json[:-16])]),\
                self.assertRaises(app.Halt):
            app.public_ids(self.home,self.lines.append,force=True)
        self.assertEqual(self.file.read_bytes(),self.raw)

    def test_offline_snapshot_used_even_with_legacy_retry_flag(self):
        snapshot=self.home/'snapshot.csv'
        snapshot.write_bytes(self.raw)
        (self.home/'wikidata-retry-v2.txt').touch()
        with patch.object(app,'BUNDLED_IDS',snapshot),patch.object(app,'BUNDLE_HASH',app.hashlib.sha256(self.raw).hexdigest()),\
                patch.object(app,'BUNDLE_COUNT',len(self.index)),\
                patch.object(app.time,'time',return_value=app.datetime.fromisoformat(app.BUNDLE_DATE).timestamp()+60),\
                patch.object(app,'urlopen',side_effect=AssertionError):
            self.assertEqual(app.public_ids(self.home,self.lines.append,fast=True),self.index)
            snapshot.write_bytes(self.raw[:-20])
            self.assertEqual(app.local_catalog(self.home,self.lines.append)[0],{})


class SearchRecoveryTests(unittest.TestCase):
    def setUp(self):
        tmp=tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home=Path(tmp.name)
        self.b=Stub()
        self.site=app.ImportSite(self.b,'ratings',audit=True,sleep=lambda _:None)
        self.site.verify()
        self.mid=INDEX[FILM.kp][0]
        self.url=f'{app.SITE}/title/{self.mid}/'
        self.other=app.SITE+'/title/'+INDEX[SEEN.kp][0]+'/'
        cm=contextlib.redirect_stdout(io.StringIO())
        cm.__enter__()
        self.addCleanup(cm.__exit__,None,None,None)

    def test_metadata_layouts_and_transliteration(self):
        for text in ('1h 50m · 2021 · Film','IMDb 7.5 | (2021)','2021PG-13',
                     'Премьера\n2021 · 90 мин','2h 19m • 2021'):
            self.assertEqual(app.search_matches([[self.url,FILM.title,text]],FILM,[FILM.title]),
                             {self.mid:FILM.title})
        self.assertEqual(app.romanized_title('Ветер и чайник'),'Veter i chaynik')
        self.assertEqual(app.romanized_title('Щука и ёж'),'Shchuka i yozh')
        self.assertFalse(app.romanized_title('Я'))
        self.assertFalse(app.romanized_title('English'))
        self.assertFalse(app.search_matches([[self.url,FILM.title,'1h · 2021 · TV Episode']],FILM,[FILM.title]))

    def test_direct_kp_link_without_search(self):
        view=app.read_view
        def direct(browser,expr):
            if expr==app.KP_ORIGINAL:
                return [FILM.title+' (2021)','',[self.url+'?ref_=x']]
            return view(browser,expr)
        with patch.object(app,'read_view',side_effect=direct),patch.object(self.site,'search',side_effect=AssertionError):
            self.assertEqual(self.site.process(FILM,{},True)[1],self.mid)
        self.b.catalog[self.mid]=replace(FILM,kind=app.SHOW)
        with patch.object(app,'read_view',side_effect=direct),self.assertRaises(app.MatchMiss):
            self.site.process(FILM,{},True)
        self.assertFalse(self.b.writes)

    def test_romanized_search_when_russian_result_empty(self):
        x=replace(FILM,title='Ветер и чайник')
        self.b.catalog[self.mid]=replace(x,title='Veter i Chaynik')
        go=self.b.go
        def side(url):
            go(url)
            self.b.results=[[self.url,'Veter i Chaynik','2021']] if 'Veter+i+chaynik' in url else []
        with patch.object(self.b,'go',side_effect=side):
            self.assertEqual(self.site.process(x,{},True),('можно добавить',self.mid,'Veter i Chaynik'))
        self.assertFalse(self.b.writes)

    def test_missing_date_uses_real_card_then_independent_alternative(self):
        self.b.results=[[self.url,'International', '0 votes']]
        self.b.catalog[self.mid]=replace(FILM,title='International')
        self.b.akas=['Test Film']
        self.assertEqual(self.site.process(FILM,{},True)[1],self.mid)
        self.b.catalog[self.mid]=replace(FILM,title='International',year='2016')
        with self.assertRaises(app.MatchMiss):
            self.site.process(FILM,{},True)
        self.assertFalse(self.b.writes)

    def test_wrong_poster_first_unique_card_selected_after_reading_both(self):
        self.b.results=[[self.other,'Not the target',''],[self.url,'International','']]
        self.b.catalog[INDEX[SEEN.kp][0]]=replace(SEEN,title='Not the target',year='2016')
        self.b.catalog[self.mid]=replace(FILM,title='International')
        self.b.akas=[FILM.title]
        self.site.audit=False
        with patch.object(self.b,'go',wraps=self.b.go) as go:
            result=self.site.process(FILM,{},False)
            self.assertIn(self.other,[c.args[0] for c in go.call_args_list])
        self.assertEqual(result[0:2],('добавлено',self.mid))
        self.assertEqual(self.b.rated,{FILM.kp:10})
        self.assertEqual(len(self.b.writes),1)

    def test_ambiguity_after_card_reads_never_writes(self):
        self.b.results=[[self.other,'First',''],[self.url,'Second','']]
        self.b.catalog[INDEX[SEEN.kp][0]]=replace(SEEN,title='First',year=FILM.year)
        self.b.catalog[self.mid]=replace(FILM,title='Second')
        self.b.akas=[FILM.title]
        self.site.audit=False
        with self.assertRaisesRegex(app.MatchMiss,'Совпало · 2'):
            self.site.process(FILM,{},False)
        self.assertFalse(self.b.writes)

    def test_exact_name_unknown_date_other_remake_is_checked(self):
        self.b.results=[[self.other,FILM.title,''],[self.url,FILM.title,'2021']]
        self.b.catalog[INDEX[SEEN.kp][0]]=replace(FILM,year='2020')
        with self.assertRaisesRegex(app.MatchMiss,'Совпало · 2'):
            self.site.process(FILM,{},True)
        self.assertFalse(self.b.writes)

    def test_select_by_cover_records_alias_and_checks_again_before_rating(self):
        page=replace(FILM,title='International',year='2022')
        self.b.catalog[self.mid]=page
        self.site.choice_home=self.home
        self.site.audit=False
        rep=app.Report(self.home/'first',[FILM],'ratings')
        def pick(question):
            if 'ready' in question:
                self.b.go(self.url+'?ref_=fn')
                return 'ready'
            return 'yes'
        self.site.ask=pick
        self.assertTrue(app.transfer(self.site,rep,{}))
        self.assertEqual(self.b.rated,{FILM.kp:10})
        self.assertEqual(app.read_matches(self.home),{FILM.kp:self.mid})
        index=app.make_index(self.home,app.Command('clear-ratings',no_catalog=True),[FILM],
                             app.read_matches(self.home),{},print)
        self.assertEqual(index[FILM.kp],(self.mid,page.title))
        self.site.audit=True
        self.assertEqual(app.matching_destination(self.site,FILM,index),(self.mid,page.title))
        self.b.catalog[self.mid]=replace(page,title='Unrelated')
        with self.assertRaises(app.MatchMiss):
            app.matching_destination(self.site,FILM,index)
        self.assertEqual(len(self.b.writes),1)

    def test_choose_wrong_type_year_malicious_url_and_cancel_never_write(self):
        self.site.choice_home=self.home
        self.site.audit=False
        self.b.catalog[self.mid]=replace(FILM,year='2017')
        self.b.catalog[INDEX[SEEN.kp][0]]=replace(FILM,kind=app.SHOW)
        self.site.ask=unittest.mock.Mock(side_effect=['https://bad.example/title/'+self.mid+'/',
                                                       self.mid,self.other,'skip'])
        with patch.object(self.b,'go',wraps=self.b.go) as go:
            self.assertTrue(app.transfer(self.site,app.Report(self.home,[FILM],'ratings'),{}))
            self.assertFalse(any('bad.example' in c.args[0] for c in go.call_args_list))
        self.b.catalog[self.mid]=FILM
        self.site.ask=unittest.mock.Mock(side_effect=[self.url,''])
        self.assertTrue(app.transfer(self.site,app.Report(self.home,[FILM],'ratings'),{}))
        self.assertFalse(app.read_matches(self.home))
        self.assertFalse(self.b.writes)

    def test_existing_mapping_compatibility_and_clear(self):
        app.save_table(self.home/'matches.csv',('kp','imdb'),[(SEEN.kp,INDEX[SEEN.kp][0])])
        app.set_match(self.home,FILM.kp,self.mid,selected=(FILM,'International'))
        app.set_match(self.home,SERIES.kp,INDEX[SERIES.kp][0])
        self.assertEqual(app.match_records(self.home)[FILM.kp][4],'International')
        app.set_match(self.home,FILM.kp,'clear')
        self.assertEqual(set(app.read_matches(self.home)),{SEEN.kp,SERIES.kp})

    def test_choose_only_in_previews_and_imports(self):
        for action in app.ACTIONS:
            if action.startswith(('check-','import-')):
                self.assertTrue(app.parse_command([action,'--choose']).choose)
            else:
                with self.assertRaises(app.Halt):
                    app.parse_command([action,'--choose'])


class HistoryBrowser(Stub):
    """Модели двух списков КП и отдельной истории IMDb с теми же названиями кнопок."""
    def __init__(self):
        super().__init__()
        self.src=app.Source('1','watched')
        self.excluded=app.Source('1','watched',True)
        self.all_pages=[DATA]
        self.without_pages=[[SERIES]]
        self.viewed=2
        self.visits=[]
        self.history=set()
        self.missing=False
        self.snapshots=[]
        self.reads=0
        self.before_key=None
        self.cache=[]
        self.history_visibility='Private'

    def go(self,url):
        super().go(url)
        self.visits.append(self.active)

    def cmd(self,method,**kwargs):
        if method=='Network.setCacheDisabled':
            self.cache.append(kwargs['cacheDisabled'])
            return {}
        expr=kwargs.get('expression')
        if expr==app.KP_VIEW:
            excluded='exclude_viewed' in self.active
            src=self.excluded if excluded else self.src
            pages=self.without_pages if excluded else self.all_pages
            page=src.page(self.active)
            total=sum(map(len,pages))
            v=library(src,pages[page-1],total)
            if not excluded and self.viewed is not None:
                v['links'][0][1]=f'Все\n{total}\xa0({self.viewed}\xa0просмотрено)'
            if page<len(pages):
                sep='&' if excluded else '?'
                v['links'].append([src.url+sep+'page='+str(page+1),'Вперёд','',None])
            return {'result':{'value':v}}
        if expr==app.HISTORY_LINKS:
            assert self.active.endswith('/watchhistory/')
            self.reads+=1
            visible=self.snapshots.pop(0) if self.snapshots else self.history
            rows=[app.SITE+'/title/'+INDEX[k][0]+'/?ref_='+('wh_rvi_t_1' if self.missing else 'wh_t_1')
                  for k in visible]
            return {'result':{'value':rows}}
        return super().cmd(method,**kwargs)

    def tree(self):
        if self.active.endswith('/watchhistory/'):
            return tree('Your watch history',[('button','Toggle account menu'),
                        ('heading','Your watch history',{'level':1}),('button',self.history_visibility)])
        if '/title/' not in self.active:
            return super().tree()
        x=self.current()
        root=x.title+' ('+('TV Series ' if x.kind==app.SHOW else '')+x.year+') - IMDb'
        score=self.rated.get(x.kp)
        marked=x.kp in self.history or score
        return tree(root,[('button','Toggle account menu'),('heading',x.title,{'level':1}),
                    ('StaticText','Your rating'),('button','Your rating: '+str(score) if score else 'Rate '+x.title),
                    ('button','Add to Watchlist'),('button','Watched '+x.title if marked
                     else 'Mark '+x.title+' as watched'),('heading','More like this',{'level':2}),
                    ('button','Mark '+x.title+' as watched')])

    def activate(self,node,*,before_key):
        x=self.current()
        assert node['backendDOMNodeId']==6 and app.name(node)=='Mark '+x.title+' as watched'
        if self.before_key:
            self.before_key()
        before_key()
        assert x.kp not in self.history and x.kp not in self.rated
        self.history.add(x.kp)
        self.writes.append(x.kp)
        if self.lost:
            raise app.BrowserError('interrupted')


class ScanBrowser(HistoryBrowser):
    def __init__(self):
        super().__init__()
        self.planned=[SEEN,SERIES]
        self.fail=False

    def cmd(self,method,**kwargs):
        if kwargs.get('expression')==app.KP_VIEW and 'planned-to-watch' in self.active:
            if self.fail:
                raise app.BrowserError('interrupted')
            return {'result':{'value':library(app.Source('1','watchlist'),self.planned)}}
        return super().cmd(method,**kwargs)


class ProfileLandingBrowser(ScanBrowser):
    """Кинопоиск иногда возвращает главную профиля вместо запрошенного списка."""
    def __init__(self,owner='84'):
        super().__init__()
        self.src=app.Source(owner,'watched')
        self.excluded=app.Source(owner,'watched',True)
        self.plans=app.Source(owner,'watchlist')
        self.profile=f'{app.KP_SITE}/user/{owner}/'
        self.account=dict(header=True,profile=True,own=True,links=[])
        self.landing={}
        self.status={}

    def go(self,url):
        super().go(url)
        self.active=self.landing.pop(url,url)

    def cmd(self,method,**kwargs):
        expr=kwargs.get('expression')
        if expr==app.KP_PROFILE_STATUS:
            return {'result':{'value':self.status}}
        if expr==app.KP_ACCOUNT:
            return {'result':{'value':self.account}}
        if expr==app.KP_VIEW and 'planned-to-watch' in self.active:
            return {'result':{'value':library(self.plans,self.planned)}}
        if expr in (app.KP_HISTORY,app.KP_WATCH_COUNT):
            return {'result':{'value':2}}
        return super().cmd(method,**kwargs)


class ProfileRedirectTests(unittest.TestCase):
    def setUp(self):
        tmp=tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home=Path(tmp.name)
        self.b=ProfileLandingBrowser()
        output=contextlib.redirect_stdout(io.StringIO())
        output.__enter__()
        self.addCleanup(output.__exit__,None,None,None)

    def scan(self,sleep=lambda _:None):
        return app.scan_library(self.b,self.home,self.b.src.owner,stop=lambda:False,sleep=sleep)

    def test_auto_login_from_profile_or_section_without_header_link(self):
        for owner in ('42','76201'):
            b=ProfileLandingBrowser(owner)
            for page in (b.profile,b.src.url,b.plans.url):
                with self.subTest(page=page),patch.object(app,'prompt',side_effect=AssertionError('unexpected prompt')):
                    b.landing[app.KP_SITE+'/']=page
                    self.assertEqual(app.login_source(b,sleep=lambda _:None,pending=lambda:False),owner)
                    self.assertFalse(b.writes)

    def test_scan_recovers_each_page_with_original_filters(self):
        b=self.b
        b.all_pages=[[FILM],[SERIES,SEEN]]
        b.viewed=1
        b.without_pages=[[SERIES],[FILM]]
        urls=[b.src.url,b.src.url+'?page=2',b.excluded.url,b.excluded.url+'&page=2',b.plans.url]
        b.landing=dict.fromkeys(urls,b.profile.rstrip('/')+'?from=login')
        lib=self.scan()
        self.assertEqual(b.visits,[url for url in urls for _ in range(2)])
        self.assertEqual(lib.owner,'84')
        self.assertEqual(lib.watched,{'103'})
        self.assertEqual(len(lib.planned),2)
        self.assertEqual(app.Library.load(self.home),lib)
        self.assertFalse(b.writes)

    def test_slow_initial_redirect_is_not_repeated(self):
        b=self.b
        b.landing[b.src.url]=b.profile
        def finish(_):
            if b.active==b.profile:
                b.active=b.src.url
        self.scan(sleep=finish)
        self.assertEqual(b.visits,[b.src.url,b.excluded.url,b.plans.url])

    def test_page_change_while_reading_owner_avoids_a_second_request(self):
        b=self.b
        b.landing[b.src.url]=b.profile
        original=app.read_view
        def read(browser,expr):
            if expr==app.KP_ACCOUNT and browser.active==b.profile:
                browser.active=b.src.url
                raise app.BrowserError('Execution context was destroyed')
            return original(browser,expr)
        with patch.object(app,'read_view',side_effect=read):
            self.scan()
        self.assertEqual(b.visits.count(b.src.url),1)

    def test_loop_stops_and_keeps_last_scan(self):
        b=self.b
        old=self.scan()
        before=(self.home/'library.csv').read_bytes()
        b.visits.clear()
        b.landing[b.src.url]=b.profile
        def bounce(_):
            b.active=b.profile
        with self.assertRaisesRegex(app.Halt,'снова вернул в профиль'):
            self.scan(sleep=bounce)
        self.assertEqual(b.visits,[b.src.url,b.src.url])
        self.assertEqual(app.Library.load(self.home),old)
        self.assertEqual((self.home/'library.csv').read_bytes(),before)
        self.assertFalse(b.writes)

    def test_no_retry_for_guest_foreign_or_unconfirmed_profile(self):
        foreign=app.KP_SITE+'/user/777/'
        for url,account in [(foreign,{}),(self.b.profile,dict(links=[foreign])),
                            (self.b.profile,dict(own=False,links=[foreign])),(self.b.profile,dict(guest=True)),
                            (self.b.profile,dict(own=False))]:
            with self.subTest(url=url,account=account):
                self.b=b=ProfileLandingBrowser()
                b.landing[b.src.url]=url
                b.account.update(account)
                with self.assertRaisesRegex(app.Halt,'другой профиль|Не подтверждён вход'):
                    self.scan()
                self.assertEqual(b.visits,[b.src.url])
                self.assertFalse((self.home/'library.json').exists())
                self.assertFalse(b.writes)

    def test_no_retry_for_challenge_or_limit(self):
        for status in (dict(status=429),dict(apiLimit=True),dict(challenge=True),dict(status=403)):
            with self.subTest(status=status):
                self.b=b=ProfileLandingBrowser()
                b.landing[b.src.url]=b.profile
                b.status=status
                with self.assertRaisesRegex(app.Halt,'429|робот|403'):
                    self.scan()
                self.assertEqual(b.visits,[b.src.url])

    def test_read_only_counter_follows_profile_redirect(self):
        for watched in (True,False):
            b=ProfileLandingBrowser('338')
            b.account=dict(links=[b.profile])
            url=b.src.url if watched else b.profile+'votes/'
            b.landing[url]=b.profile
            self.assertEqual(app.live_count(b,b.src,watched,lambda _:None,expected=2),2)
            self.assertEqual(b.visits,[url,url])
            self.assertFalse(b.writes)
            self.assertEqual(b.cache,[True,False])


@unittest.skipUnless(os.name=='nt' and os.environ.get('KP_TEST_BROWSER') in ('1','edge'),
                     'Для локального теста задай KP_TEST_BROWSER=1 или KP_TEST_BROWSER=edge')
class ProfileMarkupTests(unittest.TestCase):
    """Тот же JS, что и при входе, в локальной странице без запросов к Кинопоиску."""
    @classmethod
    def setUpClass(cls):
        import base64
        import html
        import subprocess
        if os.environ.get('KP_TEST_BROWSER')=='edge':
            paths=[Path(os.environ[k])/'Microsoft/Edge/Application/msedge.exe'
                   for k in ('ProgramFiles(x86)','ProgramFiles','LOCALAPPDATA') if k in os.environ]
            exe=next(p for p in paths if p.is_file())
        else:
            exe=app.find_browser()
        variants={
            'owner':('84','<button>Изменить фон</button><button>Добавить друзей</button>'
                     '<button aria-label="Изменить профиль" title="Изменить профиль"></button>'),
            'background':('','<button>Изменить фон</button>'),
            'aria':('','<button aria-label="Изменить профиль"></button>'),
            'title':('','<button title="Редактировать профиль"></button>'),
            'header':('84',''),
            'unknown':('',''),
            'guest':('84','<button>Войти</button>'),
            'conflict':('555','<button>Изменить фон</button>'),
            'visitor':('555','<button>Подписаться</button>'),
        }
        page="""<!doctype html><meta charset="utf-8"><body><script>
        const card='<li><header><a href="#/user/987/">Рекомендация</a></header>'+
                   '<button>Скрыть рекомендацию</button><button>Подписаться</button></li>';
        const result={};
        for(const [name,[id,controls]] of Object.entries("""+json.dumps(variants)+""")){
            const link=id?'<a href="#/user/'+id+'/movies/planned-to-watch/">Буду смотреть</a>':'';
            document.body.innerHTML='<header>'+link+'<button>Меню профиля</button></header>'+
              '<main>'+controls+'<button>Поделиться</button><h2>Вы можете их знать</h2>'+
              '<ul>'+card.repeat(20)+'</ul><nav><a href="#/user/84/movies/voted-watched/">Оценки</a></nav></main>';
            result[name]="""+app.KP_ACCOUNT+""";
            result[name].links=result[name].links.map(href=>href.split('#')[1]);
        }
        document.body.textContent=JSON.stringify(result);
        </script>"""
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            args=[str(exe),'--user-data-dir='+tmp,'--no-first-run','--no-default-browser-check',
                  '--headless=new','--disable-background-networking','--dump-dom',
                  'data:text/html;base64,'+base64.b64encode(page.encode()).decode()]
            proc=subprocess.run(args,input=b'',capture_output=True,timeout=25,creationflags=subprocess.CREATE_NO_WINDOW)
            if proc.returncode:
                raise RuntimeError(f'Тест разметки завершился с кодом {proc.returncode}')
            body=proc.stdout.decode('utf-8').split('<body>',1)[1].split('</body>',1)[0]
            cls.views=json.loads(html.unescape(body))
            for view in cls.views.values():
                view['links']=[app.KP_SITE+path for path in view['links']]

    def test_owner_with_twenty_suggested_profiles_can_scan(self):
        b=ProfileLandingBrowser()
        b.account=self.views['owner']
        self.assertTrue(b.account['own'])
        self.assertEqual(b.account['links'],[b.plans.url])
        b.landing[b.src.url]=b.profile
        with tempfile.TemporaryDirectory() as home,contextlib.redirect_stdout(io.StringIO()),\
                patch.object(app,'prompt',side_effect=AssertionError('unexpected prompt')):
            owner=app.login_source(b,b.src.owner,for_scan=True,sleep=lambda _:None,pending=lambda:False)
            lib=app.scan_library(b,Path(home),owner,sleep=lambda _:None,stop=lambda:False,reuse_first=True)
            self.assertEqual(lib.owner,b.src.owner)
            self.assertEqual(len(lib.rows),3)
            self.assertEqual(b.visits,[b.src.url,b.src.url,b.excluded.url,b.plans.url])
            self.assertFalse(b.writes)

    def test_owner_without_header_link(self):
        for case in ('background','aria','title'):
            with self.subTest(case=case):
                self.assertEqual(app.detect_source(app.KP_SITE+'/user/84/',self.views[case]),'84')

    def test_suggested_profiles_are_neither_login_nor_account_switch(self):
        url=app.KP_SITE+'/user/84/'
        self.assertEqual(app.detect_source(url,self.views['header']),'84')
        for case in ('unknown','guest','conflict','visitor'):
            with self.subTest(case=case),self.assertRaises(app.Halt):
                app.detect_source(url,self.views[case])


class StartupTests(unittest.TestCase):
    def setUp(self):
        tmp=tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home=Path(tmp.name)
        self.b=ScanBrowser()
        self.out=io.StringIO()
        cm=contextlib.redirect_stdout(self.out)
        cm.__enter__()
        self.addCleanup(cm.__exit__,None,None,None)

    def test_auto_login_on_existing_profile_needs_two_stable_reads(self):
        with patch.object(app,'prompt',side_effect=AssertionError('unexpected prompt')),\
                patch.object(self.b,'cmd',wraps=self.b.cmd) as read:
            owner=app.login_source(self.b,'1',sleep=lambda _:None,pending=lambda:False)
        self.assertEqual(owner,'1')
        self.assertEqual(self.b.visits,[app.KP_SITE+'/user/1/'])
        self.assertEqual(read.call_count,2)
        self.assertFalse(self.b.writes)

    def test_open_profile_url_alone_does_not_confirm_identity(self):
        self.b.go(app.KP_SITE+'/user/1/')
        with patch.object(app,'read_view',return_value={'header':True,'profile':True}),self.assertRaises(app.Halt):
            app.discover_source(self.b,automatic=True)
        with patch.object(app,'read_view',return_value={'header':True,'profile':True}),self.assertRaises(app.Halt):
            app.discover_source(self.b,automatic=False)
        guest={'links':[self.b.src.url],'guest':True}
        with patch.object(app,'read_view',return_value=guest),self.assertRaises(app.Halt):
            app.discover_source(self.b,automatic=True)

    def test_guest_login_and_transient_navigation_do_not_block(self):
        logged={'links':[self.b.src.url],'guest':False}
        views=[{'links':[],'guest':True},logged,app.BrowserError('navigating'),logged,logged]
        with patch.object(app,'read_view',side_effect=views) as read,\
                patch.object(app,'prompt',side_effect=AssertionError('ready is not required')):
            self.assertEqual(app.login_source(self.b,sleep=lambda _:None,pending=lambda:False),'1')
        self.assertEqual(read.call_count,5)

    def test_mismatch_and_cancel_never_start_scan(self):
        original=fixture_library(self.home)
        with patch.object(app,'discover_source',return_value='2'),\
                patch.object(app,'prompt',side_effect=app.Cancelled),\
                patch.object(app,'scan_library',side_effect=AssertionError('foreign account')),\
                self.assertRaises(app.Cancelled):
            app.start_transfer(self.b,self.home,app.Command('scan'))
        self.assertEqual(original,app.Library.load(self.home))
        self.assertFalse(self.b.writes)

    def test_manual_enter_or_ready_and_new_tab(self):
        for value in ('','ready'):
            with patch.object(app,'prompt',return_value=value) as choose:
                self.assertEqual(app.login_source(self.b,pending=lambda:True),'1')
            self.assertIn(value,choose.call_args.args[1])
        self.b.go(app.KP_SITE+'/')
        pages=[{'targetId':str(i),'url':app.KP_SITE+f'/user/{i}/'} for i in (1,2)]
        def attach(target):
            self.b.target=target
            self.b.go(pages[0]['url'])
        with patch.object(self.b,'pages',return_value=pages),patch.object(self.b,'attach',create=True,side_effect=attach):
            self.assertEqual(app.discover_source(self.b,automatic=True,existing={'2'}),'1')
        self.assertEqual(self.b.target,'1')

    def test_scan_to_completion_with_no_console_input(self):
        fixture_library(self.home)
        real_scan=app.scan_library
        with patch.object(app,'prompt',side_effect=AssertionError('prompt')),\
                patch.object(app,'scan_library',side_effect=lambda *a,**kw:real_scan(*a,sleep=lambda _:None,**kw)):
            self.assertEqual(app.start_transfer(self.b,self.home,app.parse_command(['scan'])),0)
        self.assertEqual(app.Library.load(self.home).watched,{FILM.kp,SEEN.kp})
        self.assertEqual(self.b.visits,[self.b.src.url,self.b.excluded.url,app.Source('1','watchlist').url])
        self.assertFalse(self.b.writes)
        log=(self.home/'startup.log').read_text(encoding='utf-8')
        self.assertIn('Чтение библиотеки',log)
        self.assertNotIn(app.KP_SITE,log)
        self.assertNotIn(FILM.title,log)

    def test_clear_ratings_only_asks_for_destructive_confirmation(self):
        fixture_library(self.home)
        b=CleanupBrowser()
        b.rated=b.kp_scores.copy()
        cls,old=app.ImportSite,app.cleanup
        fast=lambda b,mode,**kw:cls(b,mode,**kw,sleep=lambda _:None)
        with patch.object(app,'ImportSite',fast),patch.object(app,'make_index',return_value=INDEX),\
                patch.object(app,'prompt',side_effect=AssertionError('unexpected ready')),\
                patch.object(app,'cleanup',lambda *a:old(*a,ask=answer)),\
                patch.object(b,'go',wraps=b.go) as go:
            answer=unittest.mock.Mock(return_value='')
            self.assertEqual(app.start_transfer(b,self.home,app.parse_command(['clear-ratings'])),2)
            self.assertEqual(sum(call.args[0]==app.MY_WL for call in go.call_args_list),1)
            answer.assert_called_once()
            self.assertIn('clear-ratings 2',answer.call_args.args[0])
        self.assertFalse(b.writes)

    def test_imdb_login_after_expired_session(self):
        fixture_library(self.home)
        b=CleanupBrowser()
        cls=app.ImportSite
        fast=lambda b,mode,**kw:cls(b,mode,**kw,sleep=lambda _:None)
        verify=cls.verify
        calls=[]
        def expired(site):
            calls.append(site.mode)
            if len(calls)==1:
                raise app.Halt('Signed out')
            return verify(site)
        with patch.object(cls,'verify',expired),patch.object(app,'ImportSite',fast),\
                patch.object(app,'prompt',return_value='') as prompt,patch.object(app,'make_index',return_value=INDEX):
            self.assertEqual(app.start_transfer(b,self.home,app.parse_command(['clear-ratings','--dry-run'])),0)
            prompt.assert_called_once()
            self.assertIn('IMDb',prompt.call_args.args[0])
        self.assertEqual(calls,['ratings','ratings'])
        self.assertFalse(b.writes)


class ScanPageTests(unittest.TestCase):
    def setUp(self):
        tmp=tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home=Path(tmp.name)
        self.src=app.Source('1','ratings')
        self.b=ScanBrowser()
        self.view=library(self.src,DATA)
        self.view.update(status=200,posters=3)
        self.view['links'].pop(0)
        self.view['counters']=['Все 3 (2 просмотрено)']
        self.logs=[]

    def scan(self):
        original=self.b.cmd
        def fake(method,**kw):
            if kw.get('expression')==app.KP_VIEW and self.b.active==self.src.url:
                return {'result':{'value':self.view}}
            if kw.get('expression')==app.KP_HISTORY:
                return {'result':{'value':2}}
            return original(method,**kw)
        with patch.object(self.b,'cmd',side_effect=fake),contextlib.redirect_stdout(io.StringIO()):
            return app.scan_library(self.b,self.home,'1',log=self.logs.append,stop=lambda:False,sleep=lambda _:None)

    def test_tab_counter_headings_and_badge(self):
        self.view['heading']='Оценки и просмотры (3)'
        self.view['links'][0][3]='Ваша оценка: 10/10'
        self.view['links'][2][3]='Моя оценка 1'
        self.view['links'][3][1]='Тестовый сериал\nдрама\n2022'
        lib=self.scan()
        self.assertEqual(list(lib.rows),list(reversed(DATA)))
        self.assertEqual(lib.watched,{'101','103'})
        self.assertEqual(len(self.b.visits),3)
        self.assertFalse(self.b.writes)

    def test_counter_formats_and_conflict(self):
        for label,expected in [('Все\n337 (334 просмотрено)',(337,334)),('Все 3 фильма и сериала',(3,None)),
                               ('Все 1\u202f234 (просмотрено 1 200)',(1234,1200)),('ВСЕ (0)',(0,None)),
                               ('Онлайн 3 (2 просмотрено)',None),('Все 3 онлайн 2',None),
                               ('Все 337 просмотрено',None),('Все 337 334 просмотрено',(337,334))]:
            self.assertEqual(app.counter_values(label),expected)
        self.view['counters'].append('Все 4')
        with self.assertRaisesRegex(app.NotReady,'не совпадают'):
            self.src.parse(self.view,1)
        self.assertEqual(self.src.page(self.src.url+'?sort=date&order=desc'),1)
        self.assertIsNone(self.src.page(self.src.url+'?sort=date&b=films'))

    def test_unknown_badge_without_score_uses_history_once(self):
        self.view['links'][4][3]='Уже смотрел'
        lib=self.scan()
        self.assertEqual(list(lib.rows),list(reversed(DATA)))
        self.assertEqual(self.b.visits.count(self.src.url),1)
        self.assertEqual(self.b.visits.count(app.KP_SITE+'/user/1/votes/'),1)
        self.assertFalse(self.b.writes)

    def test_owner_controls_only_on_own_profile(self):
        account=dict(header=True,profile=True,own=True,links=[])
        original=app.read_view
        def read(browser,expr):
            return account if expr==app.KP_ACCOUNT else original(browser,expr)
        with patch.object(app,'read_view',side_effect=read):
            self.assertEqual(len(self.scan().rows),3)
            account['own']=False
            with self.assertRaisesRegex(app.Halt,'владельца'):
                self.scan()
            account.update(own=True,links=[app.KP_SITE+'/user/2/'])
            with self.assertRaisesRegex(app.Halt,'другой профиль'):
                self.scan()
        self.assertFalse(self.b.writes)

    def test_server_errors_and_challenge_no_retries(self):
        for fields,reason in [({'status':429},'HTTP 429'),({'status':403},'HTTP 403'),
                              ({'status':503},'HTTP 503'),({'challenge':True},'не робот'),
                              ({'denied':True},'доступ'),({'limited':True},'частоту')]:
            with self.subTest(fields=fields):
                view={**self.view,**fields}
                with patch.object(self,'view',view),self.assertRaisesRegex(app.Halt,reason):
                    self.scan()
                self.assertEqual(self.b.visits,[self.src.url])
                self.b.visits.clear()
                self.assertFalse(self.b.cache[-1])
                self.assertFalse((self.home/'library.json').exists())

    def test_missing_counter_safe_diagnostic_and_one_navigation(self):
        original=fixture_library(self.home)
        self.view['counters']=[]
        self.view['page']='PRIVATE DATA'
        self.view['links'][0][0]+='?key=SECRET'
        with self.assertRaisesRegex(app.Halt,'вкладке «Все»'):
            self.scan()
        self.assertEqual(self.b.visits,[self.src.url])
        self.assertEqual(app.Library.load(self.home),original)
        log=(self.home/'scan.log').read_text(encoding='utf-8')
        for part in ('HTTP 200','карточек 3','постеров 3','счётчиков «Все» 0','Остановлено'):
            self.assertIn(part,log)
        for part in ('PRIVATE DATA','SECRET',FILM.title,'https://','/user/'):
            self.assertNotIn(part,log)

    def test_watch_count_without_links_requires_explicit_viewed_count(self):
        self.view['links']=[]
        with patch.object(app,'read_view',return_value=self.view):
            self.assertEqual(app.live_count(self.b,self.src,True,lambda _:None),2)
            self.view['counters']=['Все 3']
            with self.assertRaises(app.Halt):
                app.live_count(self.b,self.src,True,lambda _:None)
            self.view['counters']=['Все 0']
            self.assertEqual(app.live_count(self.b,self.src,True,lambda _:None),0)
            self.view['counters']=['Все 3 (4 просмотрено)']
            with self.assertRaises(app.Halt):
                app.live_count(self.b,self.src,True,lambda _:None)

    def test_history_rate_limit_no_retries(self):
        with patch.object(app,'read_view',return_value={'status':429}),self.assertRaisesRegex(app.Halt,'HTTP 429'):
            app.live_count(self.b,self.src,False,lambda _:None,expected=1)
        self.assertEqual(len(self.b.visits),1)
        self.assertFalse(self.b.cache[-1])

    def test_incomplete_page_with_limited_request(self):
        self.view.update(counters=[],apiLimit=True)
        with self.assertRaisesRegex(app.Halt,'HTTP 429'):
            self.scan()
        self.assertEqual(self.b.visits,[self.src.url])
        self.assertFalse(self.b.writes)

    def test_contradiction_with_history_preserves_table(self):
        previous=fixture_library(self.home)
        csvfile=(self.home/'library.csv').read_bytes()
        self.view['links'][4][3]=None
        with patch.object(app,'live_count',return_value=1),self.assertRaisesRegex(app.Halt,'Таблица не изменена'):
            self.scan()
        self.assertEqual(app.Library.load(self.home),previous)
        self.assertEqual((self.home/'library.csv').read_bytes(),csvfile)
        self.assertFalse(self.b.writes)

    def test_fallback_checks_film_without_pressing(self):
        b=CleanupBrowser()
        rows=[replace(FILM,score=None),SERIES,SEEN]
        with patch.object(b,'activate',side_effect=AssertionError):
            got=app.recover_scores(b,self.src,rows,{'101','103'},self.logs.append,lambda:False,lambda _:None)
        self.assertEqual(got,DATA)
        self.assertFalse(b.writes)
        self.assertFalse(hasattr(app.KinopoiskCardReader,'press'))

    def test_fallback_many_ambiguous_checks_only_verified_history_ids(self):
        b=CleanupBrowser()
        rows=[replace(FILM,score=None),SERIES,SEEN,replace(SEEN,kp='104'),replace(SEEN,kp='105')]
        original=app.read_view
        def read(browser,expr):
            if expr==app.KP_HISTORY_IDS:
                return ids
            return original(browser,expr)
        with patch.object(app,'read_view',side_effect=read),patch.object(b,'go',wraps=b.go) as go:
            ids=['101','102']
            got=app.recover_scores(b,self.src,rows,{'101','103','104','105'},self.logs.append,lambda:False,lambda _:None)
            self.assertEqual(got[:3],DATA)
            self.assertEqual([x.args[0] for x in go.call_args_list],[app.KP_SITE+'/user/1/votes/',FILM.url])
            ids=['101','999']
            with self.assertRaisesRegex(app.Halt,'по истории'):
                app.recover_scores(b,self.src,rows,{'101','103','104','105'},self.logs.append,lambda:False,lambda _:None)
        self.assertFalse(b.writes)

    def test_fallback_rejects_owner_or_title_change_and_missing_score(self):
        b=CleanupBrowser()
        for uid,title,score in [('2',FILM.title,10),('1','Не тот фильм',10),('1',FILM.title,None)]:
            b.kp_uid=uid
            b.kp_scores['101']=score
            rows=[replace(FILM,score=None,title=title),SERIES]
            with self.assertRaises(app.Halt):
                app.recover_scores(b,self.src,rows,{'101'},self.logs.append,lambda:False,lambda _:None)
            self.assertFalse(b.writes)


class LibraryTests(unittest.TestCase):
    def setUp(self):
        tmp=tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home=Path(tmp.name)
        self.b=ScanBrowser()
        output=contextlib.redirect_stdout(io.StringIO())
        output.__enter__()
        self.addCleanup(output.__exit__,None,None,None)

    def scan(self):
        return app.scan_library(self.b,self.home,'1',stop=lambda:False,sleep=lambda _:None)

    def test_scan_once_for_all_sections(self):
        self.b.all_pages=[[FILM],[SERIES,SEEN]]
        lib=self.scan()
        self.assertEqual(self.b.visits,[self.b.src.url,self.b.src.url+'?page=2',self.b.excluded.url,
                                        app.Source('1','watchlist').url])
        self.assertEqual(lib,app.Library.load(self.home))
        for action in ('import','check','clear'):
            self.assertEqual(lib.items(app.Command(action+'-ratings')),[SERIES,FILM])
            self.assertEqual(lib.items(app.Command(action+'-watchlist')),[replace(SERIES,score=None),SEEN])
        self.assertEqual(lib.items(app.Command('import-watched')),[SEEN,replace(FILM,score=None)])
        self.assertEqual(lib.items(app.Command('clear-watched')),[SEEN,FILM])
        with (self.home/'library.csv').open(encoding='utf-8-sig',newline='') as f:
            data={d['ID КП']:d for d in csv.DictReader(f,delimiter=';')}
        self.assertEqual(len(data),3)
        self.assertEqual((data['102']['Оценка КП'],data['102']['Просмотрено'],data['102']['Буду смотреть']),
                         ('1','нет','да'))
        self.assertEqual(self.b.cache,[True,False])
        self.assertFalse(self.b.writes)

    def test_empty_sections_and_rescan(self):
        old=self.scan()
        self.b.planned=[]
        self.b.all_pages=[[]]
        self.b.viewed=0
        lib=self.scan()
        self.assertNotEqual(lib,old)
        self.assertEqual(lib.rows,())
        self.assertEqual(lib.planned,())
        self.assertEqual(lib,app.Library.load(self.home))

    def test_failed_or_interrupted_scan_preserves_both_files(self):
        old=self.scan()
        csvfile=self.home/'library.csv'
        before=csvfile.read_bytes()
        self.b.fail=True
        with self.assertRaises(app.BrowserError):
            self.scan()
        with self.assertRaises(KeyboardInterrupt):
            app.scan_library(self.b,self.home,'1',stop=lambda:True)
        self.b.fail=False
        self.b.viewed=1
        with self.assertRaises(app.Halt):
            self.scan()
        self.assertEqual(old,app.Library.load(self.home))
        self.assertEqual(before,csvfile.read_bytes())
        self.assertFalse(self.b.cache[-1])

    def test_scan_command_without_imdb_and_offline_summary(self):
        read=app.scan_library
        with patch.object(app,'prompt',return_value='ready'),patch.object(app,'ImportSite',side_effect=AssertionError),\
                patch.object(app,'scan_library',side_effect=lambda *a,**kw:read(*a,sleep=lambda _:None,**kw)) as mock:
            self.assertEqual(app.start_transfer(self.b,self.home,app.parse_command(['scan'])),0)
            mock.assert_called_once_with(self.b,self.home,'1',reuse_first=False)
        if app.os.name=='nt':
            with patch.object(app,'Browser',side_effect=AssertionError):
                self.assertEqual(app.perform(app.parse_command(['library']),self.home),0)

    def test_no_automatic_scan_even_with_rescan_or_missing_file(self):
        for mode in ('check-ratings','import-watched','clear-watchlist'):
            with self.assertRaisesRegex(app.Halt,'scan'):
                app.start_transfer(self.b,self.home,app.Command(mode,rescan=True))
        self.assertFalse(self.b.visits)
        self.scan()
        self.b.visits.clear()
        self.b.fail=True
        cls=app.ImportSite
        fast=lambda b,mode,**kw:cls(b,mode,**kw,sleep=lambda _:None)
        with patch.object(app,'prompt',return_value='ready'),patch.object(app,'ImportSite',fast),\
                patch.object(app,'make_index',return_value=INDEX),patch.object(app.Source,'_read_pages',side_effect=AssertionError):
            for action in ('check-watched','import-watched','import-watched'):
                self.assertEqual(app.start_transfer(self.b,self.home,app.Command(action,rescan=True)),0)
        self.assertTrue(all(url.startswith(app.SITE+'/') for url in self.b.visits))
        self.assertEqual(self.b.writes,[SEEN.kp,FILM.kp])

    def test_damaged_table_wrong_profile_and_changed_source(self):
        old=self.scan()
        with patch.object(app,'login_source',return_value='2'),self.assertRaises(app.Halt):
            app.start_transfer(self.b,self.home,app.Command('scan'))
        self.assertEqual(old,app.Library.load(self.home))
        path=self.home/'library.json'
        path.write_text(path.read_text(encoding='utf-8-sig').replace('"score": 10','"score": 1'),encoding='utf-8')
        with self.assertRaisesRegex(app.Halt,'scan'):
            app.Library.load(self.home)
        with self.assertRaises(ValueError):
            replace(old,planned=(replace(SEEN,title='Other'),))

    def test_removal_updates_only_the_requested_field(self):
        lib=self.scan()
        after=lib.removed('clear-ratings',{'101','102'})
        self.assertFalse(after.items(app.Command('import-ratings')))
        self.assertEqual(after.watched,lib.watched)
        self.assertEqual(after.planned,lib.planned)
        self.assertEqual(after.removed('clear-watched',{'101'}).watched,{'103'})
        with self.assertRaises(app.Halt):
            lib.removed('clear-watched',{'101'})


class HistoryTests(unittest.TestCase):
    def setUp(self):
        tmp=tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home=Path(tmp.name)
        self.b=HistoryBrowser()
        self.src=self.b.src
        cm=contextlib.redirect_stdout(io.StringIO())
        cm.__enter__()
        self.addCleanup(cm.__exit__,None,None,None)

    def collect(self):
        return self.src.collect(self.b,stop=lambda:False,sleep=lambda _:None)

    def setup_site(self,audit=False):
        entries=self.collect()
        site=app.ImportSite(self.b,'watched',audit=audit,sleep=lambda _:None,ask=lambda _:self.fail())
        owner=site.verify()
        rep=app.Report(app.report_path(self.home,self.src,owner,audit),entries,'watched',index=INDEX)
        return site,rep

    def test_exact_complement_unrated_and_rated(self):
        self.b.all_pages=[[FILM],[SERIES,SEEN]]
        self.assertEqual(self.collect(),[SEEN,replace(FILM,score=None)])
        self.assertEqual(self.b.cache,[True,False])
        self.assertIn(self.b.excluded.url,self.b.visits)
        self.assertNotIn('?b=exclude_viewed',self.src.url)

    def test_filter_is_paged_and_scoped(self):
        self.b.without_pages=[[SERIES],[FILM]]
        self.b.viewed=1
        self.assertEqual(self.collect(),[SEEN])
        url=self.b.excluded.url+'&page=2'
        self.assertIn(url,self.b.visits)
        for src in (self.src,app.Source('1','ratings')):
            self.assertIsNone(src.page(url))
        for bad in (self.src.url,url+'&b=films',url+'&page=3',url.replace('/1/','/2/')):
            self.assertIsNone(self.b.excluded.page(bad))

    def test_large_library_17_pages(self):
        entries=[replace(SERIES if i%2 else SEEN,kp=str(i+1),title=f'Карточка {i+1}') for i in range(337)]
        excluded=[entries[0],entries[187],entries[-1]]
        self.b.all_pages=[entries[i:i+20] for i in range(0,len(entries),20)]
        self.b.without_pages=[excluded]
        self.b.viewed=334
        rows=self.collect()
        self.assertEqual(len(rows),334)
        self.assertEqual({x.kp for x in rows},{x.kp for x in entries if x not in excluded})
        self.assertEqual(len(self.b.visits),18)
        self.assertTrue(all(x.score is None for x in rows))

    def test_no_filter_needed_if_everyone_watched(self):
        self.b.viewed=3
        self.assertEqual(len(self.collect()),3)
        self.assertNotIn(self.b.excluded.url,self.b.visits)

    def test_no_watched_titles(self):
        self.b.viewed=None
        self.b.without_pages=[DATA]
        self.assertEqual(self.collect(),[])
        self.b.all_pages=[[]]
        self.assertEqual(self.collect(),[])

    def test_counter_and_metadata_mismatch_stop(self):
        for count,other in [(4,SERIES),(1,SERIES),(None,SERIES),(2,replace(SERIES,kp='999')),
                            (2,replace(SERIES,kind=app.FILM)),(2,replace(SERIES,year='2019'))]:
            self.b.viewed=count
            self.b.without_pages=[[other]]
            with self.assertRaises(app.Halt):
                self.collect()
            self.assertFalse(self.b.cache[-1])

    def test_private_is_required_for_history_itself(self):
        self.b.privacy='Private'
        for value in ('Public','Unknown'):
            self.b.history_visibility=value
            with self.assertRaises(app.Halt):
                self.setup_site()
        self.b.history_visibility='Private'
        self.b.privacy='Public'
        site,_=self.setup_site()
        self.assertEqual(site.destination,app.SITE+'/user/p.synthetic/watchhistory/')
        self.assertFalse(self.b.writes)

    def test_audit_and_rated_title(self):
        self.b.rated[FILM.kp]=5
        self.b.history_visibility='Public'
        site,rep=self.setup_site(True)
        app.transfer(site,rep,INDEX)
        self.assertEqual(rep.results[SEEN.kp][0],'можно добавить')
        self.assertEqual(rep.results[FILM.kp][0],'уже просмотрено')
        self.assertFalse(self.b.writes)
        self.assertEqual(self.b.rated,{FILM.kp:5})

    def test_write_only_watched_and_check_list(self):
        self.b.without_pages=[[FILM]]
        self.b.listed.add(SEEN.kp)
        site,rep=self.setup_site()
        app.transfer(site,rep,INDEX)
        self.assertEqual(self.b.writes,[SEEN.kp,SERIES.kp])
        self.assertEqual(self.b.listed,{SEEN.kp})
        self.assertFalse(self.b.rated)
        self.assertTrue(all(v[0]=='добавлено' for v in rep.results.values()))
        self.assertEqual(self.b.visits.count(site.destination),2)
        self.assertEqual(self.b.reads,1)

    def test_only_top_level_exact_button(self):
        def action(*buttons):
            ns=tree('Title (2020) - IMDb',[('button','Toggle account menu'),
                ('heading','Title',{'level':1}),('StaticText','Your rating'),('button','Rate Title'),
                *buttons,('heading','More like this',{'level':2}),('button','Mark Title as watched')])
            return app.watched_action(ns,'Title')
        add=('button','Mark Title as watched')
        for args in [(),(('button','Mark Other as watched'),),(('button','Mark as watched'),),
                     (add,add),(add,('button','Watched Title')),((*add,{'disabled':True}),),
                     ((*add,{'pressed':'true'}),),(('button','Add to Watchlist'),),
                     (('button','Your rating: 7'),)]:
            with self.assertRaises(app.NotReady):
                action(*args)
        self.assertEqual(action(add)[0],'add')

    def test_check_at_focus_rejects_profile_or_button_change(self):
        site,rep=self.setup_site()
        self.b.before_key=lambda:self.b.history.add(SEEN.kp)
        with self.assertRaises(app.Halt):
            app.transfer(site,rep,INDEX)
        self.b.history.clear()
        self.b.before_key=lambda:setattr(self.b,'uid','ur456')
        with self.assertRaises(app.Halt):
            app.transfer(site,app.Report(rep.folder,rep.items,'watched'),INDEX)
        self.assertFalse(self.b.writes)

    def test_library_missing_id_is_not_success(self):
        self.b.missing=True
        site,rep=self.setup_site()
        self.assertTrue(app.transfer(site,rep,INDEX))
        self.assertEqual(set(rep.waiting()),{SEEN.kp,FILM.kp})
        self.assertEqual(self.b.writes,[SEEN.kp,FILM.kp])
        self.assertEqual(self.b.reads,3)
        self.assertTrue(all(v[0] not in rep.ok for v in rep.results.values()))
        self.assertFalse(app.history_ids(['https://wrong.test/title/tt0000101/?ref_=wh_t_1',
                                         app.SITE+'/title/tt0000101/?ref_=wh_rvi_t_1']))

    def test_slow_list_is_confirmed_in_batches_without_clicking_twice(self):
        site,rep=self.setup_site()
        self.b.snapshots=[set(),{FILM.kp}]
        self.assertTrue(app.transfer(site,rep,INDEX))
        self.assertEqual(self.b.writes,[SEEN.kp,FILM.kp])
        self.assertEqual(self.b.reads,3)
        self.assertEqual(len([s for s in rep.results.values() if s[0]=='добавлено']),2)
        self.assertFalse(rep.waiting())
        self.assertFalse(self.b.cache[-1])

    def test_unreadable_search_retries_once_but_challenge_stops(self):
        site,_=self.setup_site()
        mid=INDEX[SEEN.kp][0]
        with patch.object(site,'original',return_value=''),patch.object(site,'search',
                side_effect=[app.IncompleteRead('timeout'),{mid:True}]) as search:
            self.assertEqual(site.resolve(SEEN,{})[0],mid)
            self.assertEqual(search.call_count,2)
        with patch.object(site,'original',return_value=''),patch.object(site,'search',
                side_effect=app.IncompleteRead('timeout')) as search:
            with self.assertRaises(app.IncompleteRead):
                site.resolve(SEEN,{})
            self.assertEqual(search.call_count,2)
            self.b.go(app.MY_WL)
            self.b.block=True
            with self.assertRaises(app.Halt):
                site.resolve(SEEN,{})
            self.assertEqual(search.call_count,3)
        self.assertFalse(self.b.writes)

    def test_periodic_history_sync_uses_just_verified_page(self):
        site,rep=self.setup_site()
        items=[replace(SEEN,kp=str(1000+i)) for i in range(16)]
        mids={x.kp:('tt'+x.kp.zfill(7),'') for x in items}
        rep=app.Report(rep.folder,items,'watched')
        with patch.dict(INDEX,mids),patch.dict(self.b.catalog,{mids[x.kp][0]:x for x in items}):
            self.b.snapshots=[{x.kp for x in items[:14]}]
            self.assertTrue(app.transfer(site,rep,mids))
        self.assertEqual(self.b.reads,2)
        self.assertEqual(self.b.visits.count(site.destination),3)
        self.assertEqual(self.b.writes,[x.kp for x in items])
        self.assertFalse(rep.waiting())

    def test_waiting_counts_towards_limit_and_survives_restart(self):
        site,rep=self.setup_site()
        self.b.missing=True
        self.assertTrue(app.transfer(site,rep,INDEX,limit=1))
        self.assertEqual(self.b.writes,[SEEN.kp])
        self.assertEqual(rep.waiting(),{SEEN.kp:INDEX[SEEN.kp][0]})
        site,rep=self.setup_site()
        rep.restore({})
        self.assertEqual(set(rep.waiting()),{SEEN.kp})
        self.b.missing=False
        self.assertTrue(app.transfer(site,rep,INDEX,limit=1))
        self.assertEqual(self.b.writes,[SEEN.kp,FILM.kp])
        self.assertEqual(rep.results[SEEN.kp][0],'уже просмотрено')
        self.assertEqual(rep.results[FILM.kp][0],'добавлено')

    def test_previous_version_history_pause_only_recovers_exact_stage(self):
        site,rep=self.setup_site()
        mid=INDEX[SEEN.kp][0]
        rep.results[SEEN.kp]=('не подтверждено',mid,'подтверждение ID в Your watch history')
        rep.results[FILM.kp]=('не подтверждено',INDEX[FILM.kp][0],'проверка аккаунта IMDb')
        rep.save()
        for rescan in (False,True):
            current=app.Report(rep.folder,rep.items,'watched')
            current.restore({},rescan=rescan)
            self.assertEqual(set(current.results),{SEEN.kp})
            self.assertEqual(current.waiting(),{SEEN.kp:mid})
        for other in (app.Report(rep.folder,rep.items,'watched'),
                      app.Report(rep.folder,[replace(SEEN,year='2016')],'watched')):
            other.restore({SEEN.kp:'tt0000999'} if len(other.items)==2 else {})
            self.assertFalse(other.waiting())
        self.b.history.add(SEEN.kp)
        self.assertTrue(app.transfer(site,current,INDEX))
        self.assertEqual(self.b.writes,[FILM.kp])
        self.assertFalse(current.waiting())

    def test_restore_review_only_during_interrupted_import(self):
        _,rep=self.setup_site()
        rep.results[SEEN.kp]=('проверить','','Нет точного совпадения')
        rep.save()
        current=app.Report(rep.folder,rep.items,'watched')
        current.restore({})
        self.assertEqual(current.results,rep.results)
        again=app.Report(rep.folder,rep.items,'watched')
        again.restore({SEEN.kp:'tt0000999'})
        self.assertFalse(again.results)
        rep.results[FILM.kp]=('добавлено',INDEX[FILM.kp][0],'OK')
        rep.save()
        current=app.Report(rep.folder,rep.items,'watched')
        current.restore({})
        self.assertNotIn(SEEN.kp,current.results)

    def test_pending_only_cli_rechecks_without_writes_or_catalog(self):
        fixture_library(self.home,watched=('101','103'))
        site,rep=self.setup_site()
        self.b.missing=True
        app.transfer(site,rep,INDEX)
        prior=self.b.writes.copy()
        self.b.missing=False
        cls=app.ImportSite
        def fast(b,mode,**kw):
            return cls(b,mode,sleep=lambda _:None,**kw)
        with patch.object(app,'prompt',side_effect=['ready','ready']),patch.object(app,'ImportSite',fast),\
                patch.object(app,'make_index',side_effect=AssertionError),patch.object(cls,'process',side_effect=AssertionError):
            self.assertEqual(app.start_transfer(self.b,self.home,app.parse_command(['import-watched'])),0)
        current=app.Report(rep.folder,rep.items,'watched')
        current.restore({})
        self.assertEqual(self.b.writes,prior)
        self.assertFalse(current.waiting())
        self.assertEqual(len(current.results),2)

    def test_stop_after_click_preserves_pending_before_sync(self):
        site,rep=self.setup_site()
        self.assertFalse(app.transfer(site,rep,INDEX,stop=lambda:bool(self.b.writes)))
        self.assertEqual(self.b.reads,0)
        current=app.Report(rep.folder,rep.items,'watched')
        current.restore({})
        self.assertEqual(current.waiting(),{SEEN.kp:INDEX[SEEN.kp][0]})

    def test_history_private_and_account_guards_survive_deferral(self):
        site,rep=self.setup_site()
        rep.results[SEEN.kp]=(app.WAIT_HISTORY,INDEX[SEEN.kp][0],SEEN.title)
        self.b.history.add(SEEN.kp)
        self.b.history_visibility='Public'
        with self.assertRaises(app.Halt):
            app.transfer(site,rep,INDEX)
        self.b.history_visibility='Private'
        self.b.uid='ur321'
        with self.assertRaises(app.Halt):
            app.transfer(site,rep,INDEX)
        self.assertEqual(set(rep.waiting()),{SEEN.kp})
        self.assertFalse(self.b.writes)

    def test_audit_resume_and_use_search_hit_without_reusing_state(self):
        site,rep=self.setup_site(True)
        preview=app.Report(rep.folder,rep.items,'watched',index={})
        preview.results[SEEN.kp]=('можно добавить',INDEX[SEEN.kp][0],SEEN.title)
        preview.save()
        current=preview.partial(preview.path,{'можно добавить'})
        self.assertEqual(current,preview.results)
        self.b.history.add(SEEN.kp)
        site,rep=self.setup_site()
        rep=app.Report(rep.folder,rep.items,'watched')
        site.preview=rep.partial(preview.path,{'можно добавить'},include_complete=True)
        with patch.object(site,'search',side_effect=AssertionError):
            app.transfer(site,rep,{FILM.kp:INDEX[FILM.kp]})
        self.assertEqual(self.b.writes,[FILM.kp])
        self.assertEqual(rep.results[SEEN.kp][0],'уже просмотрено')

    def test_lost_confirmation_and_resume(self):
        site,rep=self.setup_site()
        self.b.lost=True
        with self.assertRaises(app.BrowserError):
            app.transfer(site,rep,INDEX)
        self.b.lost=False
        site,rep=self.setup_site()
        rep.restore({})
        self.assertFalse(rep.results)
        app.transfer(site,rep,INDEX)
        self.assertEqual(self.b.writes,[SEEN.kp,FILM.kp])
        self.assertEqual(rep.results[SEEN.kp][0],'уже просмотрено')

    def test_limit_resume_isolated_reports(self):
        site,rep=self.setup_site()
        app.transfer(site,rep,INDEX,limit=1)
        site,rep=self.setup_site()
        rep.restore({})
        self.assertEqual(rep.results[SEEN.kp][0],'уже просмотрено')
        self.assertEqual(rep.path.parent.parent.name,'watched')
        self.assertEqual(rep.path.name,'watched.csv')
        app.transfer(site,rep,INDEX)
        self.assertEqual(self.b.writes,[SEEN.kp,FILM.kp])
        self.assertNotEqual(rep.folder,app.report_path(self.home,app.Source('1','ratings'),self.b.uid,False))
        self.assertNotEqual(rep.folder,app.report_path(self.home,self.src,'ur111',False))

    def test_cli_end_to_end_and_rescan(self):
        fixture_library(self.home,watched=('101','103'))
        cls=app.ImportSite
        def fast(b,mode,**kw):
            return cls(b,mode,sleep=lambda _:None,**kw)
        with patch.object(app,'prompt',side_effect=['ready','ready']+['ready','ready','start']*2),\
                patch.object(app,'ImportSite',fast),patch.object(app,'make_index',return_value=INDEX),\
                patch.object(app,'cleanup',side_effect=AssertionError):
            for args in ('check-watched','import-watched --limit 1','import-watched --rescan'):
                self.assertEqual(app.start_transfer(self.b,self.home,app.parse_command(args.split())),0)
                if args.startswith('check'):
                    self.assertFalse(self.b.writes)
        self.assertEqual(self.b.writes,[SEEN.kp,FILM.kp])


class TwoTabs(HistoryBrowser,app.Browser):
    """Поиск работает в отдельной сессии, рядом с основной карточкой."""
    def __init__(self):
        super().__init__()
        self.worker=[]
        self.closes=0
        self.tab='about:blank'
        self.session='main'
        self.fail_lookup=False
        self.background_ready=threading.Event()
        self.results=[[app.SITE+'/title/'+INDEX[FILM.kp][0]+'/',FILM.title,FILM.year]]

    def call(self,method,params=None,*,session=None,timeout=None):
        if method=='Target.createTarget':
            assert params=={'url':'about:blank','background':True}
            return {'targetId':'helper'}
        if method=='Target.attachToTarget':
            assert params=={'targetId':'helper','flatten':True}
            return {'sessionId':'read-only'}
        if method=='Target.closeTarget':
            assert params=={'targetId':'helper'}
            self.closes+=1
            return {}
        assert session=='read-only'
        if self.fail_lookup:
            raise app.BrowserError('closed')
        if method=='Page.navigate':
            self.tab=params['url']
            self.worker.append(self.tab)
            self.background_ready.set()
            return {}
        if method=='Page.getFrameTree':
            return {'frameTree':{'frame':{'url':self.tab}}}
        if method=='Runtime.evaluate':
            if params['expression']==app.KP_ORIGINAL:
                return {'result':{'value':[FILM.title,'']}}
            if params['expression']==app.SEARCH_VIEW:
                return {'result':{'value':{'rows':self.results,'empty':not self.results}}}
        raise AssertionError(method)


class FastTests(unittest.TestCase):
    def setUp(self):
        tmp=tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home=Path(tmp.name)
        cm=contextlib.redirect_stdout(io.StringIO())
        cm.__enter__()
        self.addCleanup(cm.__exit__,None,None,None)
        self.b=TwoTabs()
        self.site=app.ImportSite(self.b,'watched',sleep=lambda _:None)
        self.site.fast=True
        self.site.verify()
        self.report=app.Report(self.home,[SEEN,replace(FILM,score=None)],'watched')
        self.index={SEEN.kp:INDEX[SEEN.kp]}

    def test_worker_starts_before_write_but_never_opens_title(self):
        self.b.before_key=lambda:self.assertTrue(self.b.background_ready.wait(2))
        app.transfer(self.site,self.report,self.index)
        self.assertEqual(self.b.writes,[SEEN.kp,FILM.kp])
        self.assertTrue(all(v[0]=='добавлено' for v in self.report.results.values()))
        self.assertEqual(self.b.worker[0],FILM.url)
        self.assertIn('/find/',self.b.worker[1])
        self.assertEqual(len(self.b.worker),2)
        self.assertNotIn(FILM.url,self.b.visits)
        self.assertEqual(self.b.session,'main')
        self.assertEqual(self.b.closes,1)
        self.assertIsNone(self.site.pipeline)

    def test_no_write_or_unneeded_lookups_in_preview(self):
        self.site.audit=True
        app.transfer(self.site,self.report,INDEX)
        self.assertFalse(self.b.writes)
        self.assertFalse(self.b.worker)
        self.assertTrue(all(v[0]=='можно добавить' for v in self.report.results.values()))

    def test_worker_failure_falls_back_to_main(self):
        self.b.fail_lookup=True
        app.transfer(self.site,self.report,self.index)
        self.assertIn(FILM.url,self.b.visits)
        self.assertEqual(self.b.writes,[SEEN.kp,FILM.kp])
        self.assertEqual(self.b.closes,1)

    def test_lost_reply_and_limit_never_trigger_next_write(self):
        self.b.lost=True
        with self.assertRaises(app.BrowserError):
            app.transfer(self.site,self.report,self.index)
        self.assertEqual(self.b.writes,[SEEN.kp])
        self.assertEqual(self.b.closes,1)
        self.assertIsNone(self.site.pipeline)

    def test_limit_no_speculative_navigation(self):
        app.transfer(self.site,self.report,self.index,limit=1)
        self.assertEqual(self.b.writes,[SEEN.kp])
        self.assertFalse(self.b.worker)

    def test_worker_has_read_only_commands(self):
        tab=app.LookupTab(self.b,'helper')
        with self.assertRaises(app.BrowserError):
            tab.go(app.SITE+'/title/tt0000101/')
        with self.assertRaises(app.BrowserError):
            tab.cmd('Input.dispatchKeyEvent',type='keyDown')
        with self.assertRaises(app.BrowserError):
            tab.cmd('Runtime.evaluate',expression='1+1',returnByValue=True)
        self.assertFalse(self.b.worker)

    def test_five_misses_continue_but_read_failures_stop(self):
        self.report.items=[replace(SEEN,kp=str(i)) for i in range(10,16)]
        for error in (app.MatchMiss('uncertain'),app.IncompleteRead('timeout')):
            self.report.results.clear()
            with patch.object(self.site,'process',side_effect=error),patch.object(self.site,'verify') as verify:
                if isinstance(error,app.MatchMiss):
                    self.assertTrue(app.transfer(self.site,self.report,{}))
                    self.assertEqual(len(self.report.results),6)
                    verify.assert_called_once()
                else:
                    with self.assertRaises(app.Halt):
                        app.transfer(self.site,self.report,{})
                    self.assertEqual(len(self.report.results),5)
        self.assertFalse(self.b.writes)

    def test_standard_mode_and_cleanup(self):
        for action in app.ACTIONS:
            if action.startswith(('check-','import-')):
                self.assertTrue(app.parse_command([action]).fast)
                self.assertFalse(app.parse_command([action,'--standard']).fast)
            else:
                self.assertFalse(app.parse_command([action]).fast)
                with self.assertRaises(app.Halt):
                    app.parse_command([action,'--standard'])
        self.site.fast=False
        app.transfer(self.site,self.report,self.index)
        self.assertFalse(self.b.worker)
        self.assertEqual(self.b.closes,0)
        self.assertEqual(self.b.writes,[SEEN.kp,FILM.kp])

    @patch.object(app,'BUNDLED_IDS',None)
    def test_catalog_backoff_and_standard_retry(self):
        with patch.object(app,'urlopen',side_effect=OSError) as remote:
            for _ in range(2):
                app.public_ids(self.home,print,fast=True)
            self.assertEqual(remote.call_count,2)
            self.assertEqual(remote.call_args.kwargs['timeout'],30)
            app.public_ids(self.home,print)
            self.assertEqual(remote.call_count,4)
            self.assertEqual(remote.call_args.kwargs['timeout'],65)

    def test_two_replies_in_reverse_order(self):
        b=app.Browser.__new__(app.Browser)
        b._init_channels()
        b.closed=False
        b.seq=0
        b.proc=None
        b.session='main'
        b.reader,tx=os.pipe()
        rx,b.writer=os.pipe()
        for fd in (tx,rx,b.writer):
            self.addCleanup(os.close,fd)
        reader=threading.Thread(target=b._receive,daemon=True)
        reader.start()
        with app.ThreadPoolExecutor(max_workers=2) as pool:
            first=pool.submit(b.call,'A',target=True,timeout=3)
            second=pool.submit(b.call,'B',session='read-only',timeout=3)
            buf=b''
            while buf.count(b'\0')<2:
                buf+=os.read(rx,4096)
            requests=[json.loads(s) for s in buf.split(b'\0') if s]
            for r in reversed(requests):
                os.write(tx,json.dumps(dict(id=r['id'],result=r['sessionId'])).encode()+b'\0')
            self.assertEqual(first.result(timeout=3),'main')
            self.assertEqual(second.result(timeout=3),'read-only')
        self.assertFalse(b.pending)


class CleanupBrowser(Stub):
    """Два независимых состояния библиотек. Все нажатия на IMDb запрещены."""
    def __init__(self):
        super().__init__()
        self.kp_scores={'101':10,'102':1}
        self.kp_list={'101','102','103'}
        self.kp_uid='1'
        self.menu=False
        self.before=None
        self.drop=False
        self.confirmed=True
        self.pressed=True
        self.library_scores=None
        self.history_total='auto'
        self.checking=False
        self.watched={x.kp for x in DATA}
        self.action_menu=False

    def go(self,url):
        self.menu=False
        self.action_menu=False
        super().go(url)

    def cmd(self,method,**kwargs):
        if method=='Network.setCacheDisabled':
            self.checking=kwargs['cacheDisabled']
            return {}
        if method=='Runtime.evaluate' and self.checking:
            scores=self.kp_scores if self.library_scores is None else self.library_scores
            if kwargs['expression']==app.KP_WATCH_COUNT:
                return {'result':{'value':len(self.watched)}}
            if kwargs['expression']==app.KP_VIEW:
                view=library(app.Source('1','ratings'),[replace(x,score=scores.get(x.kp)) for x in DATA
                                                       if x.kp in scores or x.kp in self.watched])
                return {'result':{'value':view}}
            if kwargs['expression']==app.KP_HISTORY:
                count=len(scores) if self.history_total=='auto' else self.history_total
                return {'result':{'value':count}}
        if method=='Runtime.evaluate' and kwargs['expression']==app.KP_ACCOUNT:
            src=app.Source(self.kp_uid,'watchlist')
            return {'result':{'value':{'links':[src.url],'header':True,'guest':False}}}
        return super().cmd(method,**kwargs)

    def kino(self):
        return next(x for x in DATA if x.url==self.active)

    def tree(self):
        if not self.active.startswith(app.KP_SITE+'/'):
            return super().tree()
        x=self.kino()
        score=self.kp_scores.get(x.kp)
        year=('мини–сериал' if x.kind==app.SHOW else '')+x.year
        buttons=[('heading',x.title+' ('+year+')',{'level':1}),
                 ('button','Буду смотреть',{'pressed':x.kp in self.kp_list} if self.pressed else {}),
                 ('button','Меню действий'),('StaticText','Рейтинг Кинопоиска 7.0')]
        if self.action_menu:
            buttons.extend([('button','Неинтересно',{'pressed':False}),
                            ('button','Просмотрен',{'pressed':x.kp in self.watched} if self.pressed else {})])
        if score:
            buttons.append(('button','Изменить оценку '+str(score)))
            if self.menu:
                buttons.extend([('button','Изменить оценку'),('button','Удалить оценку')])
        else:
            buttons.extend(('button','Оценка '+str(i)) for i in range(1,11))
        buttons.extend([('heading','Похожие фильмы',{'level':2}),
                        ('button','Удалить оценку'),('button','Буду смотреть',{'pressed':True}),
                        ('button','Просмотрен',{'pressed':True})])
        return tree('Карточка',buttons)

    def activate(self,node,*,before_key):
        if not self.active.startswith(app.KP_SITE+'/'):
            raise AssertionError('Запись в IMDb')
        x=self.kino()
        if self.before:
            self.before(self,node)
        before_key()
        label=app.name(node)
        if label=='Меню действий':
            self.action_menu=True
            return
        if label.startswith('Изменить оценку '):
            self.menu=True
            return
        self.writes.append((x.kp,label))
        if self.confirmed:
            if label=='Буду смотреть':
                self.kp_list.remove(x.kp)
            elif label=='Просмотрен':
                assert self.action_menu and x.kp in self.watched and x.kp not in self.kp_scores
                self.watched.remove(x.kp)
                self.action_menu=False
            else:
                assert label=='Удалить оценку' and self.menu
                self.kp_scores.pop(x.kp)
                self.menu=False
        if self.drop:
            raise app.BrowserError('Потерян ответ')


class WatchCleanupBrowser(CleanupBrowser):
    """История IMDb и отметки в Кинопоиске независимы. Запись в IMDb запрещена."""
    def __init__(self):
        super().__init__()
        self.kp_scores={}
        self.history=set(self.watched)
        self.visits=[]
        self.history_visibility='Private'

    def go(self,url):
        self.visits.append(url)
        super().go(url)

    def tree(self):
        if self.active.startswith(app.SITE+'/title/') or self.active.endswith('/watchhistory/'):
            return HistoryBrowser.tree(self)
        return super().tree()

    def kino(self):
        return next(x for x in self.catalog.values() if x.url==self.active)


@patch.object(app,'BUNDLED_IDS',None)
class WatchCleanupTests(unittest.TestCase):
    def setUp(self):
        tmp=tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home=Path(tmp.name)
        self.b=WatchCleanupBrowser()
        self.rows=[replace(x,score=None) for x in DATA]
        self.lib=fixture_library(self.home,self.rows)
        self.log=io.StringIO()
        cm=contextlib.redirect_stdout(self.log)
        cm.__enter__()
        self.addCleanup(cm.__exit__,None,None,None)

    def prior(self,statuses,*,check=False,owner=None,rows=None):
        src=app.Source('1','watched')
        folder=app.report_path(self.home,src,owner or self.b.uid,check)
        rep=app.Report(folder,rows or self.rows,'watched',index=INDEX if check else None)
        for kp,s in statuses.items():
            rep.results[kp]=(s,INDEX[kp][0],'ID подтверждён в Your watch history')
        rep.save()
        return rep

    def clear(self,args='',answer=None):
        cls,old=app.ImportSite,app.cleanup
        def fast(b,mode,**kw):
            kw['sleep']=lambda _:None
            return cls(b,mode,**kw)
        def ask(prompt):
            if answer is None:
                self.fail('unexpected cleanup confirmation')
            return answer() if callable(answer) else answer
        with patch.object(app,'ImportSite',fast),patch.object(app,'cleanup',lambda *a:old(*a,ask=ask)),\
                patch.object(app,'public_ids',side_effect=AssertionError),\
                patch.object(app,'prompt',side_effect=AssertionError):
            return app.start_transfer(self.b,self.home,app.parse_command(('clear-watched '+args).split()))

    def test_from_import_no_scores_no_clear_ratings(self):
        self.prior({'101':'добавлено','102':'уже просмотрено','103':app.WAIT_HISTORY})
        self.assertEqual(self.clear('--dry-run'),0)
        self.assertIn('К снятию в разделе «Просмотрен» — 2',self.log.getvalue())
        self.assertFalse(self.b.writes)
        self.assertFalse(any(url.startswith(app.KP_SITE) for url in self.b.visits))
        self.assertEqual(self.clear(answer=''),2)
        self.assertFalse(self.b.writes)
        self.assertEqual(self.clear('--limit 1','clear-watched 1'),0)
        self.assertEqual(len(self.b.writes),1)
        self.assertEqual(self.clear(answer='clear-watched 1'),0)
        self.assertEqual(self.b.watched,{'103'})
        self.assertEqual(app.Library.load(self.home).watched,{'103'})
        self.assertEqual(self.b.kp_list,{'101','102','103'})
        self.assertEqual(self.b.history,{'101','102','103'})
        self.assertEqual(sum(s.startswith(app.SITE+'/title/') for s in self.b.visits),2)
        self.assertFalse(any('/ratings/' in s for s in self.b.visits))
        self.assertTrue(all(action=='Просмотрен' for _,action in self.b.writes))
        self.lib.save(self.home)
        self.b.watched.add('101')
        self.clear()
        self.assertEqual(len(self.b.writes),2)

    def test_only_positive_check_with_watch_flag(self):
        self.prior({'101':'уже просмотрено','102':'можно добавить','103':'уже просмотрено'},check=True)
        self.b.history.remove('101')
        self.clear(answer='clear-watched 1')
        self.assertEqual(self.b.writes,[('103','Просмотрен')])
        self.assertIn('IMDb не подтвердил отметку Watched',self.log.getvalue())

    def test_unconfirmed_or_different_owner_never_qualifies(self):
        self.prior({'101':'добавлено'},owner='ur777')
        self.prior({'101':'проверить','102':app.WAIT_HISTORY,'103':'не подтверждено'})
        self.clear()
        self.assertIn('check-watched',self.log.getvalue())
        self.assertFalse(self.b.writes)
        self.assertFalse(any('/title/' in s for s in self.b.visits))

    def test_scored_rows_new_score_and_missing_watched(self):
        fixture_library(self.home,[FILM,*self.rows[1:]])
        self.prior({x.kp:'добавлено' for x in DATA})
        self.b.kp_scores={'101':10,'102':7}
        self.b.watched.remove('103')
        self.clear(answer='clear-watched 2')
        self.assertFalse(self.b.writes)
        self.assertEqual(self.b.kp_scores,{'101':10,'102':7})

    def test_mismatch_and_changed_mapping_are_ineligible(self):
        self.prior({'101':'уже просмотрено','102':'добавлено','103':'добавлено'},
                   rows=[replace(self.rows[0],title='Другой фильм'),*self.rows[1:]])
        app.set_match(self.home,'102','tt1234567')
        self.b.catalog[INDEX['103'][0]]=replace(SEEN,year='2016')
        self.clear()
        self.assertFalse(self.b.writes)

    def test_corrupt_or_duplicate_report_does_not_authorize(self):
        rep=self.prior({'101':'добавлено','102':'добавлено'})
        rep.results['102']=rep.results['101']
        rep.save()
        self.clear()
        self.assertFalse(self.b.writes)
        rep.items.append(rep.items[0])
        rep.save()
        with self.assertRaisesRegex(app.Halt,'Не читается'):
            self.clear()
        self.assertFalse(self.b.writes)

    def test_changed_imdb_profile_after_confirmation(self):
        self.prior({'103':'добавлено'})
        def switch():
            self.b.uid='ur777'
            return 'clear-watched 1'
        with self.assertRaisesRegex(app.Halt,'сменился аккаунт'):
            self.clear(answer=switch)
        self.assertFalse(self.b.writes)

    def test_rescan_invalidates_cached_watched_flag(self):
        self.prior({'102':'уже просмотрено'})
        self.clear('--dry-run')
        self.b.history.clear()
        self.clear('--rescan')
        self.assertFalse(self.b.writes)

    def test_large_mixed_movie_series_library(self):
        rows=[app.Entry(str(i+2000),f'Карточка {i}','2021',app.FILM if i<130 else app.SHOW) for i in range(185)]
        ids={x.kp for x in rows}
        self.b.catalog={f'tt{i+9000000}':x for i,x in enumerate(rows)}
        self.b.watched=set(ids)
        self.b.history=set(ids)
        self.b.kp_list={x.kp for x in rows[:24]}
        lib=app.Library('1','2026-01-01 10:00:00',tuple(rows),frozenset(ids),tuple(rows[:24]))
        lib.save(self.home)
        folder=app.report_path(self.home,app.Source('1','watched'),self.b.uid,False)
        rep=app.Report(folder,rows,'watched')
        rep.results={x.kp:(app.WAIT_HISTORY,mid,x.title) for mid,x in self.b.catalog.items()}
        rep.confirm_visible(set(self.b.catalog))
        with patch.object(app,'login_source',return_value='1'):
            self.assertEqual(self.clear('--dry-run'),0)
            self.assertIn('К снятию в разделе «Просмотрен» — 185 из 185',self.log.getvalue())
            self.assertEqual(self.b.watched,ids)
            self.assertFalse(self.b.writes)
            self.assertEqual(self.clear('--limit 1','clear-watched 1'),0)
            self.assertEqual(len(self.b.watched),184)
            self.assertEqual(self.clear(answer='clear-watched 184'),0)
        self.assertEqual(len(self.b.writes),185)
        self.assertFalse(self.b.watched)
        self.assertEqual(self.b.history,ids)
        self.assertEqual(self.b.kp_list,{x.kp for x in rows[:24]})
        self.assertEqual(app.Library.load(self.home).planned,lib.planned)
        self.assertFalse(app.Library.load(self.home).rows)
        self.assertEqual(sum(s.startswith(app.SITE+'/title/') for s in self.b.visits),185)

    def test_english_title_verified_via_aka_before_removal(self):
        self.prior({'103':'добавлено'})
        self.b.catalog[INDEX['103'][0]]=replace(SEEN,title='English title')
        self.b.akas=[SEEN.title]
        self.clear('--dry-run')
        self.assertIn('English title',self.log.getvalue())
        self.assertIn('К снятию в разделе «Просмотрен» — 1',self.log.getvalue())
        self.assertFalse(self.b.writes)

    def test_dry_run_resume_does_not_repeat_imdb_success(self):
        self.prior({x.kp:'добавлено' for x in self.rows})
        real=app.matching_watch
        read=[]
        def partial(site,x,index):
            read.append(x.kp)
            if len(read)==2:
                raise app.BrowserError('interrupted')
            return real(site,x,index)
        with patch.object(app,'matching_watch',partial):
            with self.assertRaises(app.BrowserError):
                self.clear('--dry-run')
            self.clear('--dry-run')
        self.assertEqual(read,['103','102','102','101'])
        self.assertFalse(self.b.writes)

    def test_confirmed_legacy_rating_and_import_can_coexist(self):
        self.b.kp_scores={'101':10}
        self.b.rated={'101':10}
        fixture_library(self.home,[FILM,*self.rows[1:]])
        site=app.ImportSite(self.b,'ratings',audit=True,sleep=lambda _:None)
        site.verify()
        site.library=app.Library.load(self.home)
        app.cleanup(site,app.Source('1','ratings'),[FILM],self.home,INDEX,app.Command('clear-ratings'),
                    ask=lambda _:'clear-ratings 1')
        self.prior({'103':'добавлено'},rows=[SEEN])
        self.clear(answer='clear-watched 2')
        self.assertEqual(self.b.watched,{'102'})
        self.assertEqual(self.b.rated,{'101':10})
        self.assertEqual(self.b.history,{'101','102','103'})

    def test_no_score_explains_which_command(self):
        with patch.object(app,'ImportSite',side_effect=AssertionError):
            self.assertEqual(app.start_transfer(self.b,self.home,app.Command('clear-ratings')),0)
        self.assertIn('числовых оценок · 0',self.log.getvalue())
        self.assertIn('clear-watched --dry-run',self.log.getvalue())
        self.assertFalse(self.b.writes)

    def test_verify_ratings_can_find_stale_zero_without_old_reports(self):
        self.b.kp_scores={'101':10}
        with patch.object(app,'ImportSite',side_effect=AssertionError):
            app.verify_ratings(self.b,app.Source('1','ratings'),self.home,stop=lambda:False,sleep=lambda _:None)
        self.assertIn('Личных оценок на сайте · 1. В таблице · 0.',self.log.getvalue())
        self.assertIn('обнови таблицу командой scan',self.log.getvalue())
        self.assertEqual(self.lib,app.Library.load(self.home))
        self.assertFalse(self.b.writes)

    def test_empty_ratings_do_not_start_browser(self):
        from types import SimpleNamespace
        from unittest.mock import Mock
        windows=SimpleNamespace(name='nt')
        with patch.dict('sys.modules',{'msvcrt':Mock()}),patch.object(app,'os',windows),\
                patch.object(app,'Browser',side_effect=AssertionError('unexpected browser')):
            self.assertEqual(app.perform(app.Command('clear-ratings'),self.home),0)
        self.assertIn('числовых оценок · 0',self.log.getvalue())


@patch.object(app,'BUNDLED_IDS',None)
class ImportCleanupTests(unittest.TestCase):
    def setUp(self):
        tmp=tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home=Path(tmp.name)
        self.b=WatchCleanupBrowser()
        self.b.kp_scores={'101':10,'102':1}
        self.lib=fixture_library(self.home)
        self.log=io.StringIO()
        cm=contextlib.redirect_stdout(self.log)
        cm.__enter__()
        self.addCleanup(cm.__exit__,None,None,None)

    def receipt(self,mode,kp,*,history=False,owner=None):
        src=app.Source('1',mode)
        items=self.lib.items(app.Command('import-'+mode))
        rep=app.Report(app.report_path(self.home,src,owner or self.b.uid,False),items,mode)
        x=next(x for x in items if x.kp==kp)
        mid=INDEX[kp][0]
        label=f'{x.title} ({x.year}) · {x.kind}'+(f' · {x.score}/10' if x.score else '')
        rep.log(f'[1/{len(items)}] '+label)
        status=app.WAIT_HISTORY if history else app.EXISTING[mode]
        rep.log(f'    {status} · {mid} · English title')
        rep.results[kp]=(status,mid,'English title')
        rep.save()
        return rep

    def run_command(self,action,answer=''):
        real=app.cleanup
        cls=app.ImportSite
        def fast(b,mode,**kw):
            kw['sleep']=lambda _:None
            return cls(b,mode,**kw)
        def ask(message):
            return answer() if callable(answer) else answer
        with patch.object(app,'ImportSite',fast),patch.object(app,'login_source',return_value='1'),\
                patch.object(app,'make_index',side_effect=AssertionError('catalog')),\
                patch.object(app,'matching_destination',side_effect=AssertionError('IMDb title')),\
                patch.object(app,'matching_watch',side_effect=AssertionError('IMDb watch history')),\
                patch.object(app,'cleanup',lambda *args:real(*args,ask=ask)):
            result=app.start_transfer(self.b,self.home,app.parse_command(action.split()))
        self.assertEqual([u for u in self.b.visits if u.startswith(app.SITE)],[app.MY_WL])
        self.b.visits.clear()
        return result

    def test_all_three_modes_use_receipts_not_title_pages(self):
        for mode,kp,button in [('watched','103','Просмотрен'),('ratings','101','Удалить оценку'),
                               ('watchlist','102','Буду смотреть')]:
            self.receipt(mode,kp)
            self.assertEqual(self.run_command('clear-'+mode+' --dry-run'),0)
            self.assertFalse(self.b.writes)
            self.assertEqual(self.run_command('clear-'+mode,'clear-'+mode+' 1'),0)
            self.assertEqual(self.b.writes,[(kp,button)])
            self.b.writes.clear()
        lib=app.Library.load(self.home)
        self.assertEqual(lib.watched,{'101','102'})
        self.assertEqual([x.kp for x in lib.planned],['103','101'])
        self.assertEqual([x.kp for x in lib.rows if x.score],['102'])
        self.assertNotIn('ожидает сверки',self.log.getvalue())

    def test_history_confirmation_required_before_direct_removal(self):
        rep=self.receipt('watched','103',history=True)
        self.run_command('clear-watched','clear-watched 1')
        self.assertFalse(self.b.writes)
        rep.confirm_visible({INDEX['103'][0]})
        self.run_command('clear-watched','clear-watched 1')
        self.assertEqual(self.b.writes,[('103','Просмотрен')])

    def test_receipt_requires_consistent_id_score_and_log(self):
        rep=self.receipt('ratings','101')
        rep.results['101']=(app.EXISTING['ratings'],'tt1234567','English title')
        rep.save()
        self.run_command('clear-ratings','clear-ratings 1')
        self.assertFalse(self.b.writes)
        self.receipt('ratings','101')
        fixture_library(self.home,rows=[replace(FILM,score=7),SERIES,SEEN])
        self.run_command('clear-ratings','clear-ratings 1')
        self.assertFalse(self.b.writes)

    def test_receipt_rejected_if_edited_after_preview(self):
        rep=self.receipt('watched','103')
        def change():
            rep.results.clear()
            rep.save()
            return 'clear-watched 1'
        with self.assertRaisesRegex(app.Halt,'отчёты изменились'):
            self.run_command('clear-watched',change)
        self.assertFalse(self.b.writes)

    def test_direct_mode_rejects_changed_kp_score(self):
        self.receipt('ratings','101')
        self.b.kp_scores['101']=7
        self.run_command('clear-ratings','clear-ratings 1')
        self.assertFalse(self.b.writes)
        self.assertEqual(app.Library.load(self.home),self.lib)

    def test_guest_header_can_finish_loading_without_sign_in(self):
        original=app.read_view
        transient=[True,True,False]
        def read(b,expr):
            if expr==app.KP_ACCOUNT and transient and transient.pop(0):
                return {'guest':True}
            return original(b,expr)
        self.receipt('watched','103')
        with patch.object(app,'read_view',read):
            self.run_command('clear-watched','clear-watched 1')
        self.assertFalse(transient)
        self.assertNotIn('Пауза ·',self.log.getvalue())
        self.assertEqual(self.b.writes,[('103','Просмотрен')])

    def test_login_loss_after_toggle_checks_result_only(self):
        self.receipt('watched','103')
        wait=app.KinopoiskCleaner.wait
        count=[]
        def expire(cleaner,*args,**kwargs):
            if cleaner.sent and not count:
                count.append(1)
                raise app.GuestHeader('temporary')
            return wait(cleaner,*args,**kwargs)
        with patch.object(app.KinopoiskCleaner,'wait',expire):
            self.run_command('clear-watched','clear-watched 1')
        self.assertEqual(count,[1])
        self.assertEqual(self.b.writes,[('103','Просмотрен')])
        self.assertNotIn('103',app.Library.load(self.home).watched)

    def test_rescan_uses_live_path_instead_of_receipts(self):
        self.receipt('watched','103')
        cmd=app.Command('clear-watched',rescan=True)
        self.assertIsNone(app.confirmed_imports(self.home,app.Source('1','ratings'),self.b.uid,cmd,
                                                self.lib.items(cmd)))

    def test_contradictory_local_id_cannot_be_removed(self):
        self.receipt('watched','103')
        with patch.object(app,'local_catalog',return_value=({'103':'tt1234567'},0)):
            self.assertEqual(self.run_command('clear-watched','clear-watched 1'),0)
        self.assertIn('в справочнике tt1234567',self.log.getvalue())
        self.assertFalse(self.b.writes)
        self.assertEqual(app.Library.load(self.home),self.lib)

    def test_receipt_requires_same_pair_and_rejects_duplicate_destination(self):
        self.receipt('watchlist','101',owner='ur888')
        src=app.Source('1','watchlist')
        cmd=app.Command('clear-watchlist')
        self.assertIsNone(app.confirmed_imports(self.home,src,self.b.uid,cmd,self.lib.items(cmd)))
        rep=self.receipt('watchlist','101')
        rep.results['102']=rep.results['101']
        rep.save()
        self.run_command('clear-watchlist','clear-watchlist 1')
        self.assertFalse(self.b.writes)

    def test_first_counter_failure_does_not_confirm_or_continue(self):
        self.receipt('ratings','101')
        with patch.object(app,'live_count',side_effect=[2,2]):
            self.assertEqual(self.run_command('clear-ratings','clear-ratings 1'),2)
        self.assertEqual(self.b.writes,[('101','Удалить оценку')])
        self.assertEqual(app.Library.load(self.home),self.lib)

    def test_full_wikidata_over_old_limit_does_not_hit_second_service(self):
        raw=b'kp,imdb\n'+b'12345,tt1234567\n'*1000001
        self.assertGreater(len(raw),16000000)
        with patch.object(app,'urlopen',return_value=io.BytesIO(raw)) as remote,\
                patch.object(app,'decode_ids',return_value={str(i):'tt1234567' for i in range(1100)}) as decode:
            self.assertEqual(len(app.public_ids(self.home,print)),1100)
            self.assertEqual(decode.call_args.args[0],raw)
            remote.assert_called_once()
            app.public_ids(self.home,print)
            remote.assert_called_once()

    def test_previous_name_warning_shown_and_missing_target_blocks(self):
        rep=self.receipt('watched','103')
        folder=rep.folder.parents[1]/'ratings'/'watched'/'20990101-010000-000000'
        src=app.Source('1','ratings')
        past=app.Report(folder,[SEEN],'ratings')
        past.path=folder/'result.csv'
        app.atom_text(folder/'backup.json',json.dumps(dict(source=src.url,imdb=self.b.uid,
                                                           action='clear-watched')))
        past.results['103']=('пропуск',INDEX['103'][0],'Проверь год выпуска · IMDb 2024')
        past.save()
        self.run_command('clear-watched --dry-run')
        self.assertIn('ранее были расхождения',self.log.getvalue())
        self.assertIn('IMDb 2024',next(self.home.rglob('plan.csv')).read_text(encoding='utf-8-sig'))
        past.results['103']=('пропуск',INDEX['103'][0],'IMDb не подтвердил отметку Watched.')
        past.save()
        self.run_command('clear-watched','clear-watched 1')
        self.assertFalse(self.b.writes)


@patch.object(app,'BUNDLED_IDS',None)
class CleanupCases(unittest.TestCase):
    def setUp(self):
        tmp=tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path=Path(tmp.name)
        self.b=CleanupBrowser()
        self.b.rated={'101':10,'102':1}
        self.b.listed={'101','102','103'}
        self.index=INDEX.copy()
        self.out=io.StringIO()
        cm=contextlib.redirect_stdout(self.out)
        cm.__enter__()
        self.addCleanup(cm.__exit__,None,None,None)

    def run_clear(self,command,answer,*,stop=lambda:False):
        cmd=app.parse_command(command.split())
        src=app.Source('1',cmd.mode)
        site=app.ImportSite(self.b,src.mode,audit=True,sleep=lambda _:None)
        site.verify()
        if command.startswith('clear-watched'):
            rows=[replace(x,score=self.b.kp_scores.get(x.kp)) for x in reversed(DATA) if x.kp in self.b.watched]
        else:
            rows=src.collect(self.b,stop=lambda:False,sleep=lambda _:None)
        def ask(message):
            self.assertTrue(list(self.path.rglob('backup.json')))
            self.assertTrue(list(self.path.rglob('plan.csv')))
            return answer() if callable(answer) else answer
        return app.cleanup(site,src,rows,self.path,self.index,cmd,ask=ask,stop=stop)

    def test_strict_commands(self):
        for line in ['clear-ratings --force','clear-all','clear-watchlist --yes',
                     'clear-watchlist --limit 0','clear-ratings --rescan --rescan','import-ratings --dry-run',
                     'clear-watchlist --limit 1 --limit 2','clear-ratings 2','verify-ratings --rescan']:
            with self.assertRaises(app.Halt):
                app.parse_command(line.split())
        cmd=app.parse_command('clear-ratings --dry-run --no-catalog --limit 1 --rescan'.split())
        self.assertTrue(cmd.cleanup and cmd.dry_run and cmd.no_catalog and cmd.rescan)
        self.assertEqual(cmd.limit,1)

    def test_new_ratings_count(self):
        src=app.Source('1','ratings')
        view=library(src,DATA)
        view['links'][0][1]='Все 3 (2 просмотрено)'
        self.assertEqual(src.parse(view,1)[0],3)

    def clear_scores_first(self):
        self.assertEqual(self.run_clear('clear-ratings','clear-ratings 2'),0)
        self.b.writes.clear()

    def test_watched_only_verified_unrated_and_present(self):
        self.clear_scores_first()
        with patch.object(app,'matching_destination',side_effect=AssertionError('second read')):
            self.assertEqual(self.run_clear('clear-watched --dry-run',lambda:self.fail('prompt')),0)
            self.assertEqual(self.run_clear('clear-watched','clear-ratings 2'),2)
            self.assertFalse(self.b.writes)
            self.assertEqual(self.run_clear('clear-watched','clear-watched 2'),0)
        self.assertEqual(self.b.writes,[('102','Просмотрен'),('101','Просмотрен')])
        self.assertEqual(self.b.watched,{'103'})
        self.assertEqual(self.b.kp_list,{'101','102','103'})
        self.assertEqual(self.b.rated,{'101':10,'102':1})
        self.assertIn('до 3, после 1',self.out.getvalue())
        self.b.watched.add('102')
        self.run_clear('clear-watched',lambda:self.fail('already handled'))
        self.assertEqual(len(self.b.writes),2)

    def test_watched_no_history_or_wrong_pair(self):
        self.run_clear('clear-watched',lambda:self.fail('no history'))
        self.clear_scores_first()
        self.b.uid='ur777'
        self.run_clear('clear-watched',lambda:self.fail('other account'))
        self.assertFalse(self.b.writes)

    def test_watched_limit_resume_and_new_rating(self):
        self.clear_scores_first()
        self.assertEqual(self.run_clear('clear-watched --limit 1','clear-watched 1'),0)
        self.b.kp_scores['101']=5
        self.run_clear('clear-watched',lambda:self.fail('new rating'))
        self.assertEqual(self.b.writes,[('102','Просмотрен')])
        self.assertEqual(self.b.kp_scores,{'101':5})

    def test_watched_stops_on_first_failed_removal(self):
        self.clear_scores_first()
        self.b.confirmed=False
        self.assertEqual(self.run_clear('clear-watched','clear-watched 2'),2)
        self.assertEqual(self.b.writes,[('102','Просмотрен')])
        result=next(self.path.glob('results/*/ratings/watched/*/result.csv')).read_text(encoding='utf-8-sig')
        self.assertNotIn(';снято;',result)
        self.assertIn('не подтверждено',result)

    def test_watched_recheck_before_key(self):
        self.clear_scores_first()
        def change(b,node):
            if app.name(node)=='Просмотрен':
                b.kp_scores[b.kino().kp]=6
        self.b.before=change
        self.run_clear('clear-watched','clear-watched 2')
        self.assertFalse(self.b.writes)
        self.assertEqual(self.b.kp_scores,{'101':6,'102':6})

    def test_watched_ambiguous_or_inactive_never_toggled(self):
        self.clear_scores_first()
        self.b.pressed=False
        with self.assertRaises(app.Halt):
            self.run_clear('clear-watched','clear-watched 2')
        self.b.pressed=True
        def change(b,node):
            if app.name(node)=='Просмотрен':
                b.watched.remove(b.kino().kp)
        self.b.before=change
        with self.assertRaises(app.Halt):
            self.run_clear('clear-watched','clear-watched 2')
        self.assertFalse(self.b.writes)

    def test_watched_click_lost_never_repeated(self):
        self.clear_scores_first()
        self.b.drop=True
        with self.assertRaises(app.BrowserError):
            self.run_clear('clear-watched','clear-watched 2')
        self.assertEqual(self.b.writes,[('102','Просмотрен')])
        self.b.drop=False
        self.assertEqual(self.run_clear('clear-watched','clear-watched 1'),0)
        self.assertEqual(self.b.writes,[('102','Просмотрен'),('101','Просмотрен')])

    def test_watched_rescan_rejects_changed_imdb(self):
        self.clear_scores_first()
        self.b.rated['102']=9
        self.run_clear('clear-watched --rescan','clear-watched 1')
        self.assertEqual(self.b.writes,[('101','Просмотрен')])

    def test_watched_expired_history_rechecks_imdb(self):
        self.clear_scores_first()
        self.b.rated.clear()
        with patch.object(app.time,'time',return_value=app.time.time()+86401),\
                patch.object(app,'matching_destination',wraps=app.matching_destination) as match:
            self.run_clear('clear-watched',lambda:self.fail('stale'))
        self.assertEqual(match.call_count,2)
        self.assertFalse(self.b.writes)

    def test_watched_skips_modified_result_csv(self):
        self.clear_scores_first()
        path=next(self.path.rglob('result.csv'))
        data=path.read_text(encoding='utf-8-sig').replace(INDEX['101'][0],'tt1234567')
        app.atom_text(path,data)
        self.run_clear('clear-watched','clear-watched 1')
        self.assertEqual(self.b.writes,[('102','Просмотрен')])

    def test_watched_account_switch_before_key(self):
        self.clear_scores_first()
        def switch(b,node):
            if app.name(node)=='Просмотрен':
                b.kp_uid='2'
        self.b.before=switch
        with self.assertRaises(app.Halt):
            self.run_clear('clear-watched','clear-watched 2')
        self.assertFalse(self.b.writes)

    def test_watched_command_uses_table_and_skips_catalog(self):
        self.clear_scores_first()
        fixture_library(self.path,rows=[replace(x,score=None) for x in DATA])
        cls=app.ImportSite
        original=app.cleanup
        def fast(b,mode,**kw):
            return cls(b,mode,sleep=lambda _:None,**kw)
        def confirm(*args):
            return original(*args,ask=lambda _:'clear-watched 2')
        with patch.object(app,'prompt',return_value='ready'),patch.object(app,'ImportSite',fast),\
                patch.object(app,'cleanup',confirm),patch.object(app,'make_index',side_effect=AssertionError):
            self.assertEqual(app.start_transfer(self.b,self.path,app.parse_command(['clear-watched'])),0)
        self.assertEqual(self.b.watched,{'103'})
        self.assertEqual(app.Library.load(self.path).watched,{'103'})

    def test_only_same_score(self):
        self.b.rated['101']=7
        self.assertEqual(self.run_clear('clear-ratings','clear-ratings 1'),0)
        self.assertEqual(self.b.writes,[('102','Удалить оценку')])
        self.assertEqual(self.b.kp_scores,{'101':10})
        self.assertEqual(self.b.kp_list,{'101','102','103'})
        self.assertEqual(self.b.rated,{'101':7,'102':1})
        data=json.loads(next(self.path.rglob('backup.json')).read_text(encoding='utf-8-sig'))
        self.assertEqual({x['kp']:x['score'] for x in data['entries']},{'101':10,'102':1})
        self.assertIn('расхождение',next(self.path.rglob('result.csv')).read_text(encoding='utf-8-sig'))

    def test_confirm_from_library_not_card(self):
        # Обе карточки показывают пустые звёзды. В библиотеке один балл остался.
        def delayed(b,node):
            if app.name(node)=='Удалить оценку':
                b.library_scores={'101':10}
        self.b.before=delayed
        self.assertEqual(self.run_clear('clear-ratings','clear-ratings 2'),2)
        with next(self.path.rglob('result.csv')).open(encoding='utf-8-sig',newline='') as f:
            states={r['ID КП']:r['Статус'] for r in csv.DictReader(f,delimiter=';')}
        # Первое снятие подтверждено отдельно. После второго число не уменьшилось.
        self.assertEqual(states,{'101':'не подтверждено','102':'снято'})
        self.assertEqual(len(self.b.writes),2)
        self.assertIn('до 2, после 1',self.out.getvalue())

    def test_verification_distinguishes_watched_from_scores(self):
        self.assertEqual(self.run_clear('clear-ratings','clear-ratings 2'),0)
        self.assertIn('до 2, после 0',self.out.getvalue())
        self.assertIn('По карточкам и счётчику подтверждено 2 из 2',self.out.getvalue())
        self.assertFalse(self.b.checking)

    def test_incomplete_or_conflicting_history_cannot_confirm(self):
        for value in (None,2):
            with self.subTest(value=value):
                self.b=CleanupBrowser()
                self.b.rated=self.b.kp_scores.copy()
                self.b.history_total=value
                if value is None:
                    with self.assertRaises(app.Halt):
                        self.run_clear('clear-ratings','clear-ratings 2')
                else:
                    self.assertEqual(self.run_clear('clear-ratings','clear-ratings 2'),2)
                result=sorted(self.path.rglob('result.csv'))[-1].read_text(encoding='utf-8-sig')
                self.assertNotIn(';снято;',result)
                self.assertFalse(self.b.checking)
                self.assertEqual(len(self.b.writes),0 if value is None else 1)

    def test_read_only_verification_joins_runs_without_imdb_or_new_clicks(self):
        self.run_clear('clear-ratings --limit 1','clear-ratings 1')
        self.b.pages_data={1:library(app.Source('1','ratings'),[FILM,SEEN])}
        self.run_clear('clear-ratings','clear-ratings 1')
        self.b.writes.clear()
        original={f:f.read_bytes() for f in self.path.rglob('result.csv')}
        self.b.library_scores={'102':8}
        with patch.object(app,'prompt',return_value='ready'),patch.object(app,'ImportSite',side_effect=AssertionError),\
                patch.object(self.b,'go',wraps=self.b.go) as go:
            code=app.start_transfer(self.b,self.path,app.parse_command(['verify-ratings']))
        self.assertEqual(code,2)
        self.assertTrue(all(c.args[0].startswith(app.KP_SITE+'/') for c in go.call_args_list))
        self.assertFalse(self.b.writes)
        self.assertEqual(original,{f:f.read_bytes() for f in original})
        with next(self.path.rglob('verification.csv')).open(encoding='utf-8-sig',newline='') as f:
            self.assertEqual({r['ID КП']:r['Сейчас'] for r in csv.DictReader(f,delimiter=';')},{'102':'8','101':''})

    def test_profile_switch_during_verification(self):
        self.b.kp_uid='2'
        with self.assertRaises(app.Halt):
            app.rating_snapshot(self.b,app.Source('1','ratings'),print,lambda:False,lambda _:None)
        self.assertFalse(self.b.checking)
        self.assertFalse(self.b.writes)

    def test_only_in_watchlist(self):
        self.b.listed={'101','103'}
        self.assertEqual(self.run_clear('clear-watchlist','clear-watchlist 2'),0)
        self.assertEqual(self.b.kp_list,{'102'})
        self.assertEqual(self.b.kp_scores,{'101':10,'102':1})
        self.assertEqual(self.b.listed,{'101','103'})
        self.assertEqual(len(self.b.writes),2)

    def test_dry_runs_never_ask_or_write(self):
        for mode in ('ratings','watchlist'):
            self.assertEqual(self.run_clear('clear-'+mode+' --dry-run',lambda:self.fail('prompt')),0)
        self.assertFalse(self.b.writes)
        self.assertEqual(len(list(self.path.rglob('backup.json'))),2)

    def test_no_blanket_confirmation(self):
        for reply in ('','back','start','yes','clear-ratings 2','clear-watchlist 2'):
            self.assertEqual(self.run_clear('clear-watchlist',reply),2)
        self.assertFalse(self.b.writes)

    def test_limit_and_repeated_run(self):
        self.assertEqual(self.run_clear('clear-watchlist --limit 1','clear-watchlist 1'),0)
        self.assertEqual(len(self.b.writes),1)
        self.assertEqual(self.run_clear('clear-watchlist','clear-watchlist 3'),0)
        self.assertEqual(len(self.b.writes),3)
        self.assertEqual(len(list(self.path.rglob('backup.json'))),2)

    def test_old_report_does_not_authorize(self):
        src=app.Source('1','ratings')
        rep=app.Report(app.report_path(self.path,src,self.b.uid,False),[FILM],'ratings')
        rep.results['101']=('добавлено',INDEX['101'][0],'')
        rep.save()
        old=rep.path.read_bytes()
        self.b.rated.clear()
        self.run_clear('clear-ratings',lambda:self.fail('nothing to clear'))
        self.assertFalse(self.b.writes)
        self.assertEqual(old,rep.path.read_bytes())

    def test_ambiguous_destinations(self):
        self.index['101']=self.index['102']
        self.run_clear('clear-ratings',lambda:self.fail('ambiguous'))
        self.assertFalse(self.b.writes)

    def test_conflicting_title_same_year_and_score(self):
        self.b.catalog[INDEX['101'][0]]=replace(FILM,title='Другой фильм')
        self.b.rated.pop('102')
        self.run_clear('clear-ratings',lambda:self.fail('wrong title'))
        self.assertFalse(self.b.writes)

    def saved_index(self,title='International',mid=None,owner=None,state='уже просмотрено'):
        src=app.Source('1','watched')
        row=replace(FILM,score=None)
        rep=app.Report(app.report_path(self.path,src,owner or self.b.uid,False),[row],'watched')
        rep.results[row.kp]=(state,mid or INDEX[row.kp][0],title)
        rep.save()
        with patch.object(app,'public_ids',return_value={FILM.kp:INDEX[FILM.kp][0]}),\
                patch.object(app,'title_links',return_value={}):
            return app.make_index(self.path,app.Command('clear-ratings'),[FILM],{},{},print,
                                  source=app.Source('1','ratings'),owner=self.b.uid)

    def test_confirmed_translation_and_adjacent_year_still_require_the_same_rating(self):
        mid=INDEX[FILM.kp][0]
        self.b.catalog[mid]=replace(FILM,title='International',year='2020')
        self.b.rated={FILM.kp:9}
        self.index.update(self.saved_index())
        self.assertEqual(self.index[FILM.kp],(mid,'International'))
        self.run_clear('clear-ratings',lambda:self.fail('rating changed'))
        self.assertFalse(self.b.writes)
        self.b.rated[FILM.kp]=10
        self.run_clear('clear-ratings --rescan','clear-ratings 1')
        self.assertEqual(self.b.writes,[('101','Удалить оценку')])

    def test_changed_alias_does_not_authorize_another_title(self):
        mid=INDEX[FILM.kp][0]
        self.index.update(self.saved_index())
        self.b.rated={FILM.kp:10}
        for x in (replace(FILM,title='Wrong'),replace(FILM,title='International',year='2019'),
                  replace(FILM,title='International',kind=app.SHOW)):
            self.b.catalog[mid]=x
            self.run_clear('clear-ratings --rescan',lambda:self.fail('different card'))
        self.assertFalse(self.b.writes)

    def test_recover_failed_cleanup_after_new_evidence(self):
        self.b.catalog[INDEX[FILM.kp][0]]=replace(FILM,title='International')
        self.b.rated={FILM.kp:10}
        self.run_clear('clear-ratings',lambda:self.fail('unknown name'))
        self.index.update(self.saved_index())
        self.run_clear('clear-ratings','clear-ratings 1')
        self.assertEqual(self.b.writes,[('101','Удалить оценку')])

    def test_previous_version_retains_verified_rows_only(self):
        self.b.rated.pop('101')
        self.run_clear('clear-ratings --dry-run','')
        path=next(self.path.rglob('ratings-cache.json'))
        data=json.loads(path.read_text(encoding='utf-8-sig'))
        data.pop('sha256')
        for value in data['rows'].values():
            value[0]=value[0][:2]
        data['sha256']=app.RatingChecks.digest(data)
        app.atom_text(path,json.dumps(data))
        with patch.object(app,'matching_destination',wraps=app.matching_destination) as match:
            self.run_clear('clear-ratings --dry-run','')
        self.assertEqual([c.args[1].kp for c in match.call_args_list],['101'])
        self.assertFalse(self.b.writes)

    def test_changed_catalog_conflict_invalidates_cached_approval(self):
        self.b.rated.pop('102')
        self.run_clear('clear-ratings --dry-run','')
        self.index[FILM.kp]=('','')
        self.run_clear('clear-ratings',lambda:self.fail('conflict'))
        self.assertFalse(self.b.writes)

    def test_prior_wrong_account_wrong_id_and_skips_do_not_validate(self):
        self.assertEqual(self.saved_index(owner='ur222')[FILM.kp],INDEX[FILM.kp])
        self.assertEqual(self.saved_index(state='проверить')[FILM.kp],INDEX[FILM.kp])
        self.assertEqual(self.saved_index(mid='tt1234567')[FILM.kp],('',''))
        with patch.object(app,'public_ids',return_value={}),patch.object(app,'title_links',return_value={}):
            self.assertFalse(app.make_index(self.path,app.Command('clear-ratings'),[FILM],{},{},print,
                                            source=app.Source('1','ratings'),owner=self.b.uid))

    def test_prior_transliteration_retries_cached_skip_requires_exact_year_and_score(self):
        x=replace(FILM,title='Ветер')
        mid=INDEX[x.kp][0]
        self.b.catalog[mid]=replace(x,title='Veter')
        source=app.Source('1','ratings')
        cmd=app.Command('clear-ratings',no_catalog=True,dry_run=True)
        site=app.ImportSite(self.b,source.mode,audit=True,sleep=lambda _:None)
        site.verify()
        with patch.object(app,'matching_destination',side_effect=app.MatchMiss('Не найдено')):
            app.cleanup(site,source,[x],self.path,{},cmd)
        prior=app.Report(app.report_path(self.path,app.Source('1','watched'),self.b.uid,False),
                         [replace(x,score=None)],'watched')
        prior.results[x.kp]=('уже просмотрено',mid,'Veter')
        prior.save()
        index=app.make_index(self.path,cmd,[x],{},{},print,source=source,owner=self.b.uid)
        self.assertEqual(index,{x.kp:(mid,'')})
        with patch.object(app,'matching_destination',wraps=app.matching_destination) as match:
            app.cleanup(site,source,[x],self.path,index,cmd)
            match.assert_called_once()
            self.assertIn('К снятию в разделе',self.out.getvalue())
        self.assertEqual(app.matching_destination(site,x,index),(mid,'Veter'))
        self.b.rated[x.kp]=4
        with self.assertRaises(app.Review):
            app.matching_destination(site,x,index)
        self.b.rated[x.kp]=x.score
        self.b.catalog[mid]=replace(x,title='Veter',year='2020')
        with self.assertRaises(app.MatchMiss):
            app.matching_destination(site,x,index)
        self.assertFalse(self.b.writes)

    def test_no_full_reread_and_no_snapshot_change_on_count_mismatch(self):
        original=fixture_library(self.path)
        self.b.library_scores={'101':10,'102':1}
        cls,old=app.ImportSite,app.cleanup
        fast=lambda b,mode,**kw:cls(b,mode,**kw,sleep=lambda _:None)
        with patch.object(app,'ImportSite',fast),patch.object(app.Source,'_read_pages',side_effect=AssertionError),\
                patch.object(app,'prompt',return_value='ready'),patch.object(app,'make_index',return_value=INDEX),\
                patch.object(app,'cleanup',lambda *a:old(*a,ask=lambda _:'clear-ratings 2')):
            self.assertEqual(app.start_transfer(self.b,self.path,app.Command('clear-ratings')),2)
        self.assertEqual(app.Library.load(self.path),original)
        self.assertEqual(len(self.b.writes),1)

    def test_localized_title_with_exact_original(self):
        self.b.catalog[INDEX['101'][0]]=replace(FILM,title='Test Film')
        self.b.rated.pop('102')
        self.run_clear('clear-ratings','clear-ratings 1')
        self.assertEqual(self.b.writes,[('101','Удалить оценку')])

    def test_changed_kinopoisk_page_after_focus(self):
        def switch(b,node):
            b.active=FILM.url
        self.b.before=switch
        with self.assertRaises(app.Halt):
            self.run_clear('clear-watchlist','clear-watchlist 3')
        self.assertFalse(self.b.writes)

    def test_no_generic_delete_or_unpressed_toggle(self):
        ns=tree('Карточка',[('heading',FILM.title+' (2021)',{'level':1}),
                      ('button','Изменить оценку 10'),('button','Удалить'),
                      ('button','Буду смотреть',{'pressed':False})])
        self.assertIsNone(app.kp_controls(ns,FILM,'ratings')[2])
        self.assertEqual(app.kp_controls(ns,FILM,'watchlist')[0],'absent')

    def test_interruption_after_rating_click_is_not_retried(self):
        self.b.drop=True
        with self.assertRaises(app.BrowserError):
            self.run_clear('clear-ratings','clear-ratings 2')
        self.assertEqual(self.b.writes,[('102','Удалить оценку')])
        self.assertIn('не подтверждено',next(self.path.rglob('result.csv')).read_text(encoding='utf-8-sig'))

    def test_stop_after_first_change(self):
        status=self.run_clear('clear-watchlist','clear-watchlist 3',stop=lambda:bool(self.b.writes))
        self.assertEqual(status,2)
        self.assertEqual(len(self.b.writes),1)

    def test_watchlist_still_rechecks_imdb_after_preview(self):
        def undo():
            self.b.listed.clear()
            return 'clear-watchlist 1'
        self.run_clear('clear-watchlist --limit 1',undo)
        self.assertFalse(self.b.writes)

    def test_rating_one_read_and_only_kinopoisk_after_confirmation(self):
        after=[]
        def confirm():
            after.append(len(go.call_args_list))
            return 'clear-ratings 2'
        read=app.ImportSite.process_score
        with patch.object(self.b,'go',wraps=self.b.go) as go,\
                patch.object(app.ImportSite,'process_score',autospec=True,side_effect=read) as score:
            self.run_clear('clear-ratings',confirm)
        self.assertEqual(score.call_count,2)
        self.assertEqual(len([c for c in go.call_args_list if '/title/' in c.args[0]]),2)
        self.assertTrue(all(c.args[0].startswith(app.KP_SITE+'/') for c in go.call_args_list[after[0]:]))
        self.assertEqual(len(self.b.writes),2)

    def test_stop_before_plan(self):
        self.assertEqual(self.run_clear('clear-ratings','clear-ratings 2',stop=lambda:True),2)
        self.assertFalse(self.b.writes)

    def interrupted(self,action,n=1):
        stops=iter([False]*n+[True])
        self.assertEqual(self.run_clear(action,'',stop=lambda:next(stops)),2)
        return sorted(self.path.rglob('plan.csv'))[-1]

    def test_legacy_longest_plan_survives_second_disconnect(self):
        # 5.1.0 создавала новый план даже при повторном запуске после обрыва.
        self.b.listed.remove('102')
        for n in (2,1):
            plan=self.interrupted('clear-watchlist --rescan',n)
            backup=plan.with_name('backup.json')
            meta=json.loads(backup.read_text(encoding='utf-8-sig'))
            del meta['limit']
            app.atom_text(backup,json.dumps(meta))
            with plan.open(encoding='utf-8-sig',newline='') as f:
                header,*rows=csv.reader(f,delimiter=';')
            app.save_table(plan,header[:-1],[r[:-1] for r in rows])
        original={f:f.read_bytes() for f in self.path.rglob('plan.csv')}
        with patch.object(app,'matching_destination',side_effect=app.Halt('обрыв')) as match,\
                self.assertRaises(app.Halt):
            self.run_clear('clear-watchlist','')
        self.assertEqual(match.call_args.args[1].kp,'101')
        with patch.object(app,'matching_destination',wraps=app.matching_destination) as match:
            self.run_clear('clear-watchlist --dry-run',lambda:self.fail('prompt'))
        self.assertEqual([c.args[1].kp for c in match.call_args_list],['101'])
        self.assertEqual(original,{f:f.read_bytes() for f in original})
        self.assertFalse(self.b.writes)

    def test_resume_only_checks_unfinished_ratings(self):
        self.interrupted('clear-ratings')
        with patch.object(app,'matching_destination',wraps=app.matching_destination) as match:
            self.run_clear('clear-ratings','clear-ratings 2')
        self.assertEqual([c.args[1].kp for c in match.call_args_list],['101'])
        self.assertEqual([kp for kp,_ in self.b.writes],['102','101'])

    def legacy_ratings_run(self,folder,entries,done):
        src=app.Source('1','ratings')
        root=app.report_path(self.path,src,self.b.uid,True).parent/'cleanup'/folder
        rep=app.Report(root,entries,'ratings',index=INDEX)
        meta=dict(source=src.url,imdb=self.b.uid,mode='ratings',limit=0,
                  entries=[dict(vars(x),url=x.url) for x in entries])
        app.atom_text(root/'backup.json',json.dumps(meta))
        rep.path=root/'plan.csv'
        for x in done:
            rep.results[x.kp]=('к удалению',INDEX[x.kp][0],x.title)
        rep.save()
        return rep

    def test_legacy_ratings_use_original_log_time_and_exclude_consumed_matches(self):
        old=self.legacy_ratings_run('001',[SERIES,FILM],[SERIES])
        old.log('[1/2] '+SERIES.title+' ('+SERIES.year+')')
        old.log('    '+' · '.join(old.results[SERIES.kp]))
        start=int(app.time.time())
        last=self.legacy_ratings_run('002',[SERIES,FILM],[SERIES,FILM])
        last.log('[2/2] '+FILM.title+' ('+FILM.year+')')
        last.log('    '+' · '.join(last.results[FILM.kp]))
        last.results[FILM.kp]=('не подтверждено',INDEX['101'][0],'обрыв')
        last.path=last.folder/'result.csv'
        last.save()
        with patch.object(app.time,'time',return_value=start+600),\
                patch.object(app,'matching_destination',wraps=app.matching_destination) as match:
            self.run_clear('clear-ratings --dry-run','')
            self.assertEqual([c.args[1].kp for c in match.call_args_list],['101'])
        with patch.object(app.time,'time',return_value=start+86400),\
                patch.object(app,'matching_destination',wraps=app.matching_destination) as match:
            self.run_clear('clear-ratings --dry-run','')
            self.assertEqual([c.args[1].kp for c in match.call_args_list],['102'])
        self.assertFalse(self.b.writes)

    def test_legacy_csv_without_corresponding_log_cannot_authorize_ratings(self):
        rep=self.legacy_ratings_run('001',[SERIES,FILM],[SERIES,FILM])
        rep.log('[1/2] '+SERIES.title+' ('+SERIES.year+')')
        rep.log('    к удалению · tt0000999 · '+SERIES.title)
        self.b.rated.clear()
        self.run_clear('clear-ratings',lambda:self.fail('unverified plan'))
        self.assertFalse(self.b.writes)

    def test_edited_cache_cannot_turn_mismatch_into_match(self):
        self.b.rated.clear()
        self.run_clear('clear-ratings --dry-run','')
        file=next(self.path.rglob('ratings-cache.json'))
        data=json.loads(file.read_text(encoding='utf-8-sig'))
        data['rows']['101'][2]=['к удалению',INDEX['101'][0],FILM.title]
        app.atom_text(file,json.dumps(data))
        self.run_clear('clear-ratings',lambda:self.fail('edited cache'))
        self.assertFalse(self.b.writes)

    def test_rating_preview_reused_but_confirmation_and_live_score_required(self):
        self.run_clear('clear-ratings --dry-run','')
        self.assertFalse(self.b.writes)
        self.b.kp_scores['102']=8
        with patch.object(app,'matching_destination',side_effect=AssertionError('second read')):
            self.assertEqual(self.run_clear('clear-ratings',''),2)
            self.assertFalse(self.b.writes)
            self.run_clear('clear-ratings','clear-ratings 2')
        self.assertEqual(self.b.writes,[('101','Удалить оценку')])
        self.assertEqual(self.b.kp_scores,{'102':8})

    def test_ratings_resume_after_first_removal(self):
        status=self.run_clear('clear-ratings','clear-ratings 2',stop=lambda:bool(self.b.writes))
        self.assertEqual(status,2)
        self.assertEqual(self.b.writes,[('102','Удалить оценку')])
        self.b.pages_data={1:library(app.Source('1','ratings'),[FILM])}
        with patch.object(app,'matching_destination',side_effect=AssertionError('second read')):
            self.run_clear('clear-ratings','clear-ratings 1')
        self.assertEqual([kp for kp,_ in self.b.writes],['102','101'])

    def test_ratings_per_row_expiry_not_extended_on_resume(self):
        start=1700000000
        with patch.object(app.time,'time',return_value=start) as clock:
            self.interrupted('clear-ratings')
            clock.return_value+=600
            self.run_clear('clear-ratings --dry-run','')
            clock.return_value=start+24*3600-1
            with patch.object(app,'matching_destination',side_effect=AssertionError('too soon')):
                self.run_clear('clear-ratings --dry-run','')
            self.b.rated['102']=6
            clock.return_value+=1
            with patch.object(app,'matching_destination',wraps=app.matching_destination) as match:
                self.run_clear('clear-ratings','clear-ratings 1')
            self.assertEqual([c.args[1].kp for c in match.call_args_list],['102'])
        self.assertEqual(self.b.writes,[('101','Удалить оценку')])

    def test_ratings_refuse_future_cache_and_force_rescan(self):
        with patch.object(app.time,'time',return_value=1700000000) as clock:
            self.run_clear('clear-ratings --dry-run','')
            self.b.rated.clear()
            clock.return_value-=60
            self.run_clear('clear-ratings',lambda:self.fail('future cache'))
            self.b.rated={'101':10}
            self.run_clear('clear-ratings --rescan','clear-ratings 1')
        self.assertEqual(self.b.writes,[('101','Удалить оценку')])

    def test_expiry_during_confirmation_and_at_keypress(self):
        for stage in ('prompt','key'):
            with self.subTest(stage=stage),patch.object(app.time,'time',return_value=1700000000) as clock:
                def confirm():
                    if stage=='prompt':
                        clock.return_value+=86400
                    return 'clear-ratings 1'
                def change(b,node):
                    if app.name(node)=='Удалить оценку':
                        clock.return_value+=86400
                self.b.before=change
                self.run_clear('clear-ratings --limit 1 --rescan',confirm)
                self.assertFalse(self.b.writes)
                self.assertIn('устарела',sorted(self.path.rglob('result.csv'))[-1].read_text(encoding='utf-8-sig'))

    def test_ratings_account_at_keypress(self):
        def change(b,node):
            if app.name(node)=='Удалить оценку':
                b.kp_uid='7'
        self.b.before=change
        with self.assertRaisesRegex(app.Halt,'аккаунт Кинопоиска'):
            self.run_clear('clear-ratings --limit 1','clear-ratings 1')
        self.assertFalse(self.b.writes)

    def test_rating_click_lost_consumes_only_this_match(self):
        self.b.drop=True
        with self.assertRaises(app.BrowserError):
            self.run_clear('clear-ratings','clear-ratings 2')
        self.b.drop=False
        with patch.object(app,'matching_destination',wraps=app.matching_destination) as match:
            self.run_clear('clear-ratings --dry-run','')
        self.assertEqual([c.args[1].kp for c in match.call_args_list],['102'])
        self.assertEqual(self.b.writes,[('102','Удалить оценку')])

    def test_resume_by_id_after_sort_change_and_skip_without_imdb_id(self):
        del self.index[SEEN.kp]
        self.interrupted('clear-watchlist',2)
        src=app.Source('1','watchlist')
        self.b.pages_data={1:library(src,[SEEN,SERIES,FILM])}
        with patch.object(app,'matching_destination',wraps=app.matching_destination) as match:
            self.run_clear('clear-watchlist --dry-run','')
        self.assertEqual([c.args[1].kp for c in match.call_args_list],['101'])
        self.assertFalse(self.b.writes)

    def test_interrupted_rescan_does_not_revive_discarded_plan(self):
        self.interrupted('clear-watchlist',2)
        self.interrupted('clear-watchlist --rescan',1)
        with patch.object(app,'matching_destination',wraps=app.matching_destination) as match:
            self.run_clear('clear-watchlist --dry-run','')
        self.assertEqual([c.args[1].kp for c in match.call_args_list],['102','101'])
        self.assertFalse(self.b.writes)

    def test_resumed_cleanup_still_requires_new_confirmation(self):
        self.interrupted('clear-watchlist')
        self.assertEqual(self.run_clear('clear-watchlist',''),2)
        self.assertFalse(self.b.writes)
        self.assertFalse(list(self.path.rglob('result.csv')))
        with patch.object(app,'matching_destination',wraps=app.matching_destination) as match:
            self.run_clear('clear-watchlist --dry-run','')
        self.assertEqual(match.call_count,3)

    def test_restart_rechecks_changed_inputs(self):
        for change in ('score','mapping','owner','damaged','rescan'):
            with self.subTest(change=change):
                self.path=self.path/change
                self.b.pages_data=None
                self.index=INDEX.copy()
                plan=self.interrupted('clear-ratings')
                action='clear-ratings --dry-run'
                if change=='score':
                    self.b.pages_data={1:library(app.Source('1','ratings'),[FILM,replace(SERIES,score=3)])}
                elif change=='mapping':
                    self.index['102']=INDEX['101']
                elif change=='owner':
                    self.b.uid='ur777'
                elif change=='damaged':
                    next(self.path.rglob('ratings-cache.json')).write_bytes(b'\xff\xff')
                else:
                    action+=' --rescan'
                with patch.object(app,'matching_destination',wraps=app.matching_destination) as match:
                    self.run_clear(action,'')
                self.assertEqual([c.args[1].kp for c in match.call_args_list],['102','101'])
        self.assertFalse(self.b.writes)

    def test_two_card_timeouts_do_not_abort_or_authorize_removal(self):
        ready=self.b.tree
        def delayed():
            if '/title/'+INDEX['102'][0]+'/' in self.b.url():
                return tree('Loading',[('button','Toggle account menu')])
            return ready()
        with patch.object(self.b,'tree',side_effect=delayed),\
                patch.object(app.time,'monotonic',side_effect=iter(range(0,10000,25))),\
                patch.object(self.b,'go',wraps=self.b.go) as go:
            self.assertEqual(self.run_clear('clear-ratings','clear-ratings 1'),0)
        self.assertEqual(sum(INDEX['102'][0] in c.args[0] for c in go.call_args_list),2)
        self.assertIn('Тайм-аут',next(self.path.rglob('plan.csv')).read_text(encoding='utf-8-sig'))
        self.assertEqual(self.b.writes,[('101','Удалить оценку')])
        self.b.pages_data={1:library(app.Source('1','ratings'),[SERIES])}
        with patch.object(app,'matching_destination',wraps=app.matching_destination) as match:
            self.run_clear('clear-ratings --dry-run','')
        self.assertEqual(match.call_count,1)

    def test_changed_accounts(self):
        for attr,new in [('kp_uid','2'),('uid','ur222')]:
            self.b=CleanupBrowser()
            self.b.listed={'101'}
            def change():
                setattr(self.b,attr,new)
                return 'clear-watchlist 1'
            with self.assertRaises(app.Halt):
                self.run_clear('clear-watchlist',change)
            self.assertFalse(self.b.writes)

    def test_changed_score_before_key(self):
        def change(b,node):
            if app.name(node)=='Удалить оценку':
                b.kp_scores['102']=9
        self.b.before=change
        self.run_clear('clear-ratings --limit 1','clear-ratings 1')
        self.assertFalse(self.b.writes)

    def test_changed_list_before_key(self):
        self.b.before=lambda b,node:b.kp_list.clear()
        with self.assertRaises(app.Halt):
            self.run_clear('clear-watchlist','clear-watchlist 3')
        self.assertFalse(self.b.writes)

    def test_toggle_state_changes_after_focus(self):
        button=tree('Фильм',[('button','Буду смотреть',{'pressed':True})])[1]
        changed=tree('Фильм',[('button','Буду смотреть',{'pressed':False,'focused':True})])[1]
        b=object.__new__(app.Browser)
        calls=[]
        def fake_cmd(method,**kwargs):
            calls.append(method)
            if method=='Accessibility.getPartialAXTree':
                return {'nodes':[changed]}
        b.cmd=fake_cmd
        with self.assertRaises(app.BrowserError):
            b.activate(button,before_key=lambda:None)
        self.assertNotIn('Input.dispatchKeyEvent',calls)

    def test_ambiguous_pressed_state(self):
        self.b.pressed=False
        with self.assertRaises(app.Halt):
            self.run_clear('clear-watchlist','clear-watchlist 3')
        self.assertFalse(self.b.writes)

    def test_missing_backup(self):
        def corrupt():
            next(self.path.rglob('backup.json')).write_text('{}')
            return 'clear-ratings 2'
        with self.assertRaises(app.Halt):
            self.run_clear('clear-ratings',corrupt)
        self.assertFalse(self.b.writes)

    def test_lost_response_or_no_change_stops_after_one(self):
        for attr,value in [('drop',True),('confirmed',False)]:
            self.b=CleanupBrowser()
            self.b.listed={'101','102','103'}
            setattr(self.b,attr,value)
            with self.assertRaises((app.Halt,app.BrowserError)):
                self.run_clear('clear-watchlist','clear-watchlist 3')
            self.assertEqual(len(self.b.writes),1)
        for f in self.path.rglob('result.csv'):
            self.assertIn('не подтверждено',f.read_text(encoding='utf-8-sig'))

    def test_start_transfer_routes_cleanup_to_read_only_imdb(self):
        fixture_library(self.path)
        for x in DATA:
            app.set_match(self.path,x.kp,INDEX[x.kp][0])
        cls=app.ImportSite
        original=app.cleanup
        fast=lambda b,mode,**kw:cls(b,mode,**kw,sleep=lambda _:None)
        collect=app.Source.collect
        def run(*args):
            return original(*args,ask=lambda _:args[-1].action+' 1')
        with patch.object(app,'prompt',return_value='ready'),patch.object(app,'ImportSite',fast),\
                patch.object(app.Source,'collect',lambda src,b:collect(src,b,sleep=lambda _:None)),\
                patch.object(app,'cleanup',run):
            for mode in ('ratings','watchlist'):
                cmd=app.parse_command(['clear-'+mode,'--limit','1'])
                self.assertEqual(app.start_transfer(self.b,self.path,cmd),0)
        self.assertEqual(self.b.writes,[('102','Удалить оценку'),('103','Буду смотреть')])
        lib=app.Library.load(self.path)
        self.assertEqual(lib.items(app.Command('import-ratings')),[FILM])
        self.assertEqual([x.kp for x in lib.planned],['102','101'])
        self.assertEqual(len(lib.watched),3)


if __name__=='__main__':
    unittest.main()
