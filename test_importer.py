"""Автономные тесты на вымышленных аккаунтах и карточках. Сеть не нужна."""
import contextlib
from dataclasses import replace
import io
from pathlib import Path
import tempfile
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
            self.assertEqual(command.mode,action.split('-')[1])
        self.assertEqual(app.parse_command('import-ratings --limit 3 --rescan'.split()).limit,3)

    def test_bad_arguments(self):
        for s in ['profile ../folder','import-unknown','erase','check-watchlist --limit 1','import-ratings --limit 0']:
            with self.assertRaises(app.Halt):
                app.parse_command(s.split())

    def test_source_discovery(self):
        self.assertEqual(app.detect_source(
            app.KP_SITE+'/',{'links':[app.KP_SITE+'/user/2/']}),'2')
        self.assertEqual(app.detect_source(self.r.url,dict(header=True,profile=True)),'1')
        for view in [{'guest':True},{'foreign':True},{'links':[app.KP_SITE+'/user/2/']},{}]:
            with self.assertRaises(app.Halt):
                app.detect_source(self.r.url,view)

    def test_separate_profiles(self):
        paths={app.report_path(self.path,app.Source(k,mode),uid,audit)
               for k in ('1','2') for uid in ('p.test_one','ur123')
               for mode in ('ratings','watchlist') for audit in (True,False)}
        self.assertEqual(len(paths),16)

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


if __name__=='__main__':
    unittest.main()
