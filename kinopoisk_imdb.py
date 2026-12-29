"""Кинопоиск → IMDb, версия 6.2.3. Windows и Python 3.10+. Запусти без параметров для меню."""
from __future__ import annotations

import csv
import gzip
import hashlib
import io
import json
import os
import queue
import re
import subprocess
import sys
import threading
import time
import unicodedata
import xml.etree.ElementTree as ET
import zlib
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from dataclasses import dataclass, replace
from datetime import datetime
from email.utils import parsedate_to_datetime
from pathlib import Path
from urllib.parse import urlsplit, quote, parse_qs, urlencode
from http.client import HTTPException, IncompleteRead as IncompleteHTTPRead
from urllib.request import Request, urlopen
from urllib.error import HTTPError, URLError


class BrowserError(RuntimeError):
    pass


def find_browser():
    for rel in (r'Google\Chrome\Application\chrome.exe',
                r'Microsoft\Edge\Application\msedge.exe'):
        for name in ('ProgramFiles', 'ProgramFiles(x86)', 'LOCALAPPDATA'):
            if os.environ.get(name):
                path = Path(os.environ[name]) / rel
                if path.is_file():
                    return path
    raise BrowserError('Не найден Chrome или Edge. Установи Chrome для Windows.')


class Browser:
    """Синхронный клиент CDP с отдельным чтением событий и тайм-аутами."""
    def __init__(self, folder, *, test=False):
        if os.name != 'nt':
            raise BrowserError('Эта сборка рассчитана на Windows 10 или 11.')
        import msvcrt
        exe = find_browser()
        folder = Path(folder).resolve()
        folder.mkdir(parents=True, exist_ok=True)
        self.session = None
        self.proc = None
        self.seq = 0
        self._init_channels()
        self.closed = False
        read_child, self.writer = os.pipe()
        self.reader, write_child = os.pipe()
        try:
            handles = [msvcrt.get_osfhandle(fd) for fd in (read_child, write_child)]
            for handle in handles:
                os.set_handle_inheritable(handle, True)
            si = subprocess.STARTUPINFO()
            si.lpAttributeList = {'handle_list': handles}
            args = [str(exe), '--user-data-dir='+str(folder),
                    '--no-first-run', '--no-default-browser-check', '--lang=en-US',
                    '--remote-debugging-pipe',
                    '--remote-debugging-io-pipes=%d,%d' % tuple(handles),
                    '--window-size=1360,890']
            if test:
                args += ['--headless=new', '--disable-background-networking']
            args.append('about:blank')
            self.proc = subprocess.Popen(args, startupinfo=si, close_fds=True,
                                         stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                         stderr=subprocess.DEVNULL,
                                         creationflags=subprocess.CREATE_NEW_PROCESS_GROUP)
        except BaseException:
            os.close(self.reader)
            os.close(self.writer)
            raise
        finally:
            os.close(read_child)
            os.close(write_child)
        threading.Thread(target=self._receive, daemon=True).start()
        try:
            self.product = self.call('Browser.getVersion', timeout=18)['product']
            until = time.monotonic()+15
            while True:
                targets = self.pages()
                if targets:
                    break
                if time.monotonic() > until:
                    raise BrowserError('Не удалось создать рабочую вкладку.')
                time.sleep(.25)
            selected = next((t for t in targets if t['url']=='about:blank'), targets[0])
            self.attach(selected['targetId'])
        except BaseException:
            self.close()
            raise

    def _init_channels(self):
        self.pending={}
        self.disconnected=False
        self.pending_lock=threading.Lock()
        self.write_lock=threading.Lock()

    def _receive(self):
        buf = bytearray()
        try:
            while True:
                part = os.read(self.reader, 65536)
                if not part:
                    break
                buf.extend(part)
                while b'\0' in buf:
                    pos = buf.index(0)
                    frame = bytes(buf[:pos])
                    del buf[:pos+1]
                    if frame:
                        obj = json.loads(frame)
                        if 'id' in obj:
                            with self.pending_lock:
                                inbox=self.pending.get(obj['id'])
                                if inbox is not None:
                                    inbox.put(obj)
        except (OSError, ValueError):
            pass
        finally:
            os.close(self.reader)
            with self.pending_lock:
                self.disconnected=True
                for inbox in self.pending.values():
                    inbox.put(None)

    def call(self, method, params=None, *, target=False, timeout=16, session=None):
        # Ответы от двух вкладок могут приходить в любом порядке. Не держим
        # блокировку во время ожидания загрузки страницы или чтения ответа.
        inbox=queue.Queue()
        with self.pending_lock:
            if self.closed or self.disconnected:
                raise BrowserError('Связь с браузером закрыта.')
            self.seq+=1
            ident=self.seq
            self.pending[ident]=inbox
        try:
            data=dict(id=ident,method=method,params=params or {})
            if session is not None or target:
                data['sessionId']=session if session is not None else self.session
            payload=json.dumps(data,ensure_ascii=False).encode('utf-8')+b'\0'
            with self.write_lock:
                while payload:
                    payload=payload[os.write(self.writer,payload):]
            result=inbox.get(timeout=timeout)
            if result is None:
                raise BrokenPipeError()
        except queue.Empty:
            raise BrowserError('Браузер не ответил вовремя. Этап '+method+'.') from None
        except OSError:
            self.closed = True
            if self.proc and self.proc.poll()==4294930433:
                raise BrowserError('Chrome остановился при запуске службы отчётов о сбоях (Crashpad). Запусти START.bat из распакованной папки в Проводнике.') from None
            raise BrowserError('Chrome закрыл соединение. Закрой отдельное окно импортёра, если оно осталось, и запусти снова.') from None
        finally:
            with self.pending_lock:
                self.pending.pop(ident,None)
        if 'error' in result:
            raise BrowserError(method+' — '+result['error']['message'][:160])
        return result['result']

    def pages(self):
        return [t for t in self.call('Target.getTargets')['targetInfos'] if t['type']=='page']

    def attach(self, target):
        self.target = target
        self.session = self.call('Target.attachToTarget',{'targetId':target,'flatten':True})['sessionId']
        self.cmd('Accessibility.enable')

    def cmd(self, name, **params):
        return self.call(name, params, target=True)

    def go(self, url):
        response = self.call('Page.navigate',{'url':url},target=True,timeout=55)
        if response.get('errorText'):
            raise BrowserError('Страница не загрузилась. '+response['errorText'][:90])
        if response.get('isDownload'):
            raise BrowserError('Вместо страницы началась загрузка файла.')

    def url(self):
        return self.cmd('Page.getFrameTree')['frameTree']['frame']['url']

    def tree(self):
        return self.cmd('Accessibility.getFullAXTree')['nodes']

    def rating_box(self, backend):
        """Читаем только форму, в которой есть нужная звезда. Страница на диск не пишется."""
        doc = self.cmd('DOM.getDocument', depth=0)['root']['nodeId']
        selector = '[role="dialog"],dialog,.ipc-prompt,.ipc-rating-prompt,.ipc-prompt__content'
        ids = self.cmd('DOM.querySelectorAll',nodeId=doc,selector=selector)['nodeIds']
        for node_id in ids:
            root = self.cmd('DOM.describeNode',nodeId=node_id,depth=-1)['node']
            pending = [root]
            while pending:
                el = pending.pop()
                if el.get('backendNodeId') == backend:
                    return root
                pending.extend(el.get('children',[]))
        return None

    def activate(self, node, *, space=False, before_key=None):
        # Enter получает только сфокусированная кнопка внутри нашей вкладки.
        # Ни клавиатура пользователя, ни положение мыши в Windows не меняются.
        backend = node['backendDOMNodeId']
        self.cmd('Emulation.setFocusEmulationEnabled',enabled=True)
        self.cmd('DOM.scrollIntoViewIfNeeded',backendNodeId=backend)
        self.cmd('DOM.focus',backendNodeId=backend)
        if before_key is not None:
            before_key()
        partial = self.cmd('Accessibility.getPartialAXTree',backendNodeId=backend,fetchRelatives=False)['nodes']
        if not partial or not any(
            x.get('backendDOMNodeId')==backend and x.get('role',{}).get('value')=='button'
            and x.get('name',{}).get('value')==node['name']['value']
            and (before_key is None or (enabled(x) and prop(x,'pressed')==prop(node,'pressed')))
            and any(p['name']=='focused' and p['value'].get('value') for p in x.get('properties',[]))
            for x in partial
        ):
            raise BrowserError('Не удалось подтвердить фокус кнопки. Действие отменено.')
        if space:
            key = dict(key=' ', code='Space', windowsVirtualKeyCode=32, nativeVirtualKeyCode=32)
        else:
            key = dict(key='Enter', code='Enter', windowsVirtualKeyCode=13, nativeVirtualKeyCode=13)
        char = ' ' if space else '\r'
        self.cmd('Input.dispatchKeyEvent',type='keyDown',text=char,unmodifiedText=char,**key)
        self.cmd('Input.dispatchKeyEvent',type='keyUp',**key)
        return backend

    def close(self):
        if self.proc and self.proc.poll() is None and not self.closed:
            try:
                self.call('Browser.close',timeout=3)
            except (OSError,BrowserError):
                pass
        self.closed = True
        if self.writer is not None:
            os.close(self.writer)
            self.writer = None
        if self.proc:
            try:
                self.proc.wait(timeout=4)
            except subprocess.TimeoutExpired:
                pass

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()


SITE = 'https://www.imdb.com'
PRIVATE = {'private', 'приватный', 'закрытый', 'только я', 'личный', 'частный', 'только для меня'}
PUBLIC = {'public', 'semi-public', 'открытый', 'публичный', 'общедоступный', 'частично открытый'}
MENU = {'toggle account menu', 'меню аккаунта', 'меню учетной записи', 'меню учётной записи'}
RATE = ('rate', 'оценить', 'поставить оценку')
NUMBER = re.compile(r'(?:rate|оценить|оценка|поставить оценку)\s+(10|[1-9])', re.I)
PERSONAL = re.compile(r'(?:your rating|ваша оценка|ваш рейтинг)\s*[:\-]?\s*(10|[1-9])(?:\s*/\s*10)?', re.I)
# Переадресации объединённых карточек в каталоге IMDb.
LEGACY_IDS = {'tt15599574': 'tt4873118','tt8055182': 'tt6587046'}
TITLE_PATH = re.compile(r'/title/(tt[0-9]{7,9})/?')


def canonical_id(ident):
    return LEGACY_IDS.get(ident,ident)


def imdb_path(url):
    try:
        parsed=urlsplit(url)
    except ValueError:
        return ''
    if parsed.scheme!='https' or parsed.netloc!='www.imdb.com':
        return ''
    return re.sub(r'^/[a-z]{2}(?:-[a-z]{2})?/(?=title/|user/)', '/', parsed.path, count=1)


class Halt(RuntimeError):
    """Требуется остановка, продолжать автоматически нельзя."""


class WaitTimeout(Halt):
    """Истёк срок ожидания данных. Повторять можно только чтение до нажатия."""


class DifferentTitle(Halt):
    """IMDb открыл неизвестный идентификатор. Не взаимодействовать с карточкой."""


class Review(RuntimeError):
    """Отдельная карточка пропущена до ручной проверки."""


class MatchMiss(Review):
    """Данные прочитаны, но однозначного соответствия нет."""


class DifferentName(MatchMiss):
    """Год и тип подходят. Проверяем локализованное название до любых нажатий."""
    def __init__(self,title):
        self.title=title
        super().__init__('Не совпало название · '+title[:100])


class IncompleteRead(Review):
    """Временный сбой чтения. Не сохраняем его как результат суточной сверки."""


class NotReady(Exception):
    """Страница ещё загружается."""


@dataclass(frozen=True)
class Movie:
    id: str
    n: int
    title: str

    @property
    def url(self):
        return f'{SITE}/title/{self.id}/'

    def matches(self,title):
        return bool(norm(title)) and norm(title)==norm(self.title)


def norm(s):
    s = unicodedata.normalize('NFKD', s.casefold().replace('ё','е'))
    return ''.join(ch for ch in s if ch.isalnum())


def clean(s):
    return ' '.join(re.sub('[\u200B-\u200F\uFEFF]', '', str(s)).split())


def name(node):
    return clean(node.get('name',{}).get('value',''))


def role(node):
    return node.get('role',{}).get('value','')


def prop(node,key):
    return next((p['value'].get('value') for p in node.get('properties',[]) if p.get('name')==key),None)


def lines(tree):
    """В CDP узлы приходят по уровням. Восстанавливаем порядок чтения."""
    lookup = {n['nodeId']:n for n in tree}
    roots = [n for n in tree if n.get('parentId') not in lookup]
    stack = list(reversed(roots))
    visited = set()
    while stack:
        n = stack.pop()
        if n['nodeId'] in visited:
            continue
        visited.add(n['nodeId'])
        if role(n) in ('Iframe','IframePresentational'):
            continue
        if not n.get('ignored') and name(n):
            yield n
        stack.extend(lookup[i] for i in reversed(n.get('childIds',[])) if i in lookup)


def enabled(n):
    return role(n)=='button' and not prop(n,'disabled') and bool(n.get('backendDOMNodeId'))


def check_page(url,expected):
    actual=imdb_path(url)
    src,dest=TITLE_PATH.fullmatch(actual),TITLE_PATH.fullmatch(imdb_path(expected))
    if src and dest:
        if canonical_id(src[1])==canonical_id(dest[1]):
            return
        raise DifferentTitle(f'Ожидался фильм {dest[1]}, IMDb открыл {src[1]}.')
    if 'captcha' in actual.lower() or 'challenge' in actual.lower():
        raise Halt('IMDb запросил проверку. Остановлено без повторной отправки.')
    raise Halt('Не удалось подтвердить адрес IMDb. Проверь вход и страницу в окне скрипта.')


def guard(ns):
    important=' '.join(name(n) for n in ns if role(n) in ('RootWebArea','heading','alert'))[:1200]
    if re.search(r'captcha|robot check|are you a robot|verify you are human|access denied|too many requests|request blocked|подтвердите, что вы|проверка безопасности',important,re.I):
        raise Halt('IMDb запросил проверку или ограничил запросы. Автоматический перенос остановлен.')


def signed_in(ns):
    return any(role(n)=='button' and name(n).casefold() in MENU for n in ns)


@dataclass
class Card:
    label: str
    rating: int|None
    button: dict


def card(ns,movie):
    if not signed_in(ns):
        raise NotReady
    headings = [n for n in ns if role(n)=='heading' and prop(n,'level')==1]
    if not headings:
        raise NotReady
    title=name(headings[0])
    if not movie.matches(title):
        raise Review('Другое название на IMDb — '+title[:100])
    return personal_rating(ns,ns.index(headings[0]))


def personal_rating(ns,start):
    title=name(ns[start])
    section=False
    for n in ns[start+1:]:
        caption=name(n)
        if role(n)=='heading' and prop(n,'level') in (1,2):
            break
        if caption.casefold() in {'your rating','ваша оценка','view user ratings','ваш рейтинг'}:
            section=True
        if role(n)!='button':
            continue
        if 'loading rating' in caption.casefold():
            raise NotReady
        own=PERSONAL.fullmatch(caption)
        if own and section:
            return Card(title,int(own[1]),n)
        if not enabled(n):
            continue
        if (section and caption.casefold() in RATE) or any(
              caption.casefold()==action+' '+title.casefold() for action in RATE):
            return Card(title,None,n)
    raise NotReady


class FormIssue(Review):
    """Форма не подтверждена. В этом состоянии отправка запрещена."""


@dataclass
class RatingForm:
    star: dict
    submit: dict
    numbers: set[int]
    blank: bool


def modal(ns,title,score):
    """Ищем десять звёзд и кнопку отправки только в форме текущего фильма."""
    if sum(role(n)=='dialog' for n in ns)>1:
        raise Halt('На странице несколько окон. Оценка не отправлена.')
    heads=[i for i,n in enumerate(ns) if role(n) in ('heading','StaticText')
           and name(n).casefold() in {'rate this','оцените','оценить','поставьте оценку'}]
    if not heads:
        raise NotReady
    h=heads[0]
    scope=ns[max(0,h-8):]
    if any(re.search('remove (your )?rating|удалить оценку',name(n),re.I) for n in scope if role(n)=='button'):
        raise Halt('В карточке уже есть оценка. Скрипт не будет её менять.')
    visible=[n for n in ns[h+1:h+16] if role(n) in ('StaticText','heading')]
    if not any(norm(name(n))==norm(title) for n in visible):
        raise NotReady
    stars=[(int(NUMBER.fullmatch(name(n))[1]),n) for n in ns[h+1:] if enabled(n) and NUMBER.fullmatch(name(n))]
    if sorted(x[0] for x in stars)!=list(range(1,11)):
        raise NotReady
    candidates=[n for n in ns[ns.index(stars[-1][1])+1:] if role(n)=='button' and name(n).casefold() in RATE]
    if len(candidates)!=1:
        raise NotReady
    start=next((i+1 for i in range(h-1,max(-1,h-16),-1)
                if role(ns[i]) in ('dialog','button')),max(0,h-4))
    labels=[name(n) for n in ns[start:h] if role(n) in ('StaticText','image','generic','status','InlineTextBox')]
    numbers={int(s) for s in labels if re.fullmatch('10|[1-9]',s)}
    for number,btn in stars:
        if any(prop(btn,flag) in (True,'true') for flag in ('pressed','checked','selected')):
            numbers.add(number)
    return RatingForm(dict(stars)[score], candidates[0], numbers, '?' in labels)


def dom_numbers(root):
    """Независимая сверка по тексту формы, в том числе по цифре внутри SVG."""
    selected=set()
    text=[]
    stack=[root] if root else []
    while stack:
        node=stack.pop()
        raw=node.get('attributes',[])
        attrs=dict(zip(raw[::2],raw[1::2]))
        tag=node.get('nodeName','').upper()
        if tag in {'SCRIPT','STYLE','NOSCRIPT','TEMPLATE'} or 'hidden' in attrs:
            continue
        if tag=='BUTTON' or attrs.get('role')=='button':
            star=NUMBER.fullmatch(clean(attrs.get('aria-label','')))
            if star and any(attrs.get(a)=='true' for a in ('aria-pressed','aria-checked','aria-selected')):
                selected.add(int(star[1]))
            continue
        if tag=='#TEXT':
            value=clean(node.get('nodeValue',''))
            if value:
                text.append(value)
        stack.extend(reversed(node.get('children',[])))
    for i,chunk in enumerate(text):
        if chunk.casefold() in {'rate this','оцените','оценить','поставьте оценку'}:
            selected.update(int(s) for s in text[:i] if re.fullmatch('10|[1-9]',s))
            break
    return selected


class Site:
    def __init__(self,browser,*,sleep=time.sleep,timeout=32):
        self.b=browser
        self.sleep=sleep
        self.timeout=timeout
        self.last=[]
        self.evidence=[]
        self.stage='запуск'

    def open_page(self,url):
        # После Page.navigate Chrome может короткое время сообщать старый адрес.
        # Ждём только при открытии, до любых действий с формой.
        self.last=[]
        previous=self.b.url()
        self.b.go(url)
        for attempt in range(9):
            actual=self.b.url()
            try:
                check_page(actual,url)
                return
            except Halt as e:
                if attempt==8 or not (actual in (previous,'about:blank') or isinstance(e,DifferentTitle)):
                    self.evidence.append(str(e))
                    raise
                self.sleep(.35)

    def wait(self,url,step,parse,timeout=None):
        self.stage=step
        until=time.monotonic()+(timeout or self.timeout)
        while True:
            check_page(self.b.url(),url)
            try:
                ns=list(lines(self.b.tree()))
                self.last=ns
                guard(ns)
                value=parse(ns)
                check_page(self.b.url(),url)
                return value
            except NotReady:
                if time.monotonic()>=until:
                    raise WaitTimeout('Истекло время ожидания. Этап «'+step+'».') from None
                self.sleep(.45)

    def choose(self,m,current):
        """До финальной кнопки можно повторить только выбор звезды."""
        self.evidence=[]
        def get_box():
            check_page(self.b.url(),m.url)
            ns=list(lines(self.b.tree()))
            self.last=ns
            guard(ns)
            return modal(ns,current.label,m.n)
        try:
            first=self.wait(m.url,'поиск звёзд',lambda ns:modal(ns,current.label,m.n),10)
        except WaitTimeout:
            raise FormIssue('Нет формы с названием фильма и десятью звёздами. Ничего не отправлено.') from None
        if enabled(first.submit) or first.numbers:
            raise FormIssue('В форме уже выбран балл. Ничего не отправлено.')
        self.stage='проверка числа звёзд'
        target=first.star['backendDOMNodeId']
        prior_disabled=bool(prop(first.submit,'disabled'))
        self.evidence.append(f'Цель Rate {m.n}, кнопка до выбора disabled={prior_disabled}')
        activated=self.b.activate(first.star)
        self.sleep(.4)
        stable=0
        retried=False
        for attempt in range(12):
            try:
                view=get_box()
            except NotReady:
                self.sleep(.35)
                continue
            numbers=set(view.numbers)
            via='число в форме'
            if not numbers and enabled(view.submit) and hasattr(self.b,'rating_box'):
                try:
                    numbers=dom_numbers(self.b.rating_box(view.star['backendDOMNodeId']))
                    if numbers:
                        via='число в разметке'
                except BrowserError as e:
                    if self.b.closed:
                        raise
                    self.evidence.append('Разметка формы ещё недоступна')
            same=view.star['backendDOMNodeId']==target
            focused=[name(n) for n in self.last if role(n)=='button' and prop(n,'focused')]
            focus_ok=not focused or focused==[name(view.star)]
            self.evidence.append(f'Шаг {attempt+1}, балл {sorted(numbers)}, Rate активна={enabled(view.submit)}, '
                                 f'та же кнопка={same}, фокус совпадает={focus_ok}, пусто={view.blank}')
            if numbers and numbers!={m.n}:
                raise Halt(f'В форме получено {sorted(numbers)} вместо {m.n}. Отправка отменена.')
            if enabled(view.submit) and not view.blank:
                if numbers=={m.n}:
                    self.evidence.append(via)
                    return view.submit
                # В некоторых вариантах IMDb большая звезда не отдаёт число.
                # Подтверждаем переход disabled -> enabled после адресного Enter:
                # activate вернул ID только после сверки фокуса и имени Rate N.
                # Проверяем два последовательных чтения одной и той же формы.
                if (prior_disabled and same and activated==target and focus_ok
                        and name(view.star)==name(first.star)
                        and view.submit['backendDOMNodeId']==first.submit['backendDOMNodeId']):
                    stable+=1
                    if stable>=2:
                        self.evidence.append('Подтверждена цель Rate N и активация кнопки отправки')
                        return view.submit
                else:
                    stable=0
            else:
                stable=0
                # Если Enter не выбрал звезду, используем пробел. Только для
                # всё ещё пустой формы. Само сохранение не повторяется.
                if (attempt>=4 and not retried and same and not numbers and
                        prop(view.submit,'disabled') and prior_disabled and activated==target):
                    check_page(self.b.url(),m.url)
                    activated=self.b.activate(view.star,space=True)
                    retried=True
                    self.evidence.append('Повтор выбора звезды пробелом')
            self.sleep(.35)
        raise FormIssue(f'IMDb не подтвердил выбор {m.n}/10. Балл не отправлен.')

    def write(self,m):
        # Повторно читаем состояние после загрузки страницы прямо перед действием.
        self.sleep(.55)
        current=self.wait(m.url,'повторная проверка',lambda ns:card(ns,m))
        if current.rating is not None:
            return False,current.rating
        self.check_identity(before_write=True)
        check_page(self.b.url(),m.url)
        self.b.activate(current.button)
        send=self.choose(m,current)
        check_page(self.b.url(),m.url)
        self.stage='отправка оценки'
        self.check_identity()
        check_page(self.b.url(),m.url)
        self.sent=True
        self.b.activate(send)
        def confirmed(ns):
            result=card(ns,m)
            if result.rating is None:
                raise NotReady
            if result.rating!=m.n:
                raise Halt('IMDb показал другой балл. Скрипт остановился без перезаписи.')
            return result.rating
        try:
            self.wait(m.url,'ответ IMDb',confirmed,18)
        except WaitTimeout:
            self.evidence.append('Истекло время ответа. Проверка после перезагрузки без повторной отправки.')
        self.sleep(1.3)
        # Только чтение после перезагрузки. Никогда не повторяем отправку при тайм-ауте.
        self.stage='проверка сохранения после перезагрузки'
        self.open_page(m.url)
        return True,self.wait(m.url,'проверка сохранения после перезагрузки',confirmed,18)


def browser_check(b):
    # Полностью автономная страница. В ней нет кода, ссылок или данных аккаунта.
    html = ('<!doctype html><meta charset="utf-8"><title>Проверка</title>'
            '<h1>Проверка связи с браузером</h1>'
            '<button popovertarget="answer" aria-label="Rate 8">8</button>'
            '<div id="answer" popover>Проверка выполнена</div>')
    b.go('data:text/html;charset=utf-8,'+quote(html,safe=''))
    for i in range(25):
        nodes=list(lines(b.tree()))
        btn=next((x for x in nodes if enabled(x) and name(x)=='Rate 8'),None)
        if btn:
            break
        time.sleep(.15)
    else:
        raise Halt('Тест не нашёл кнопку на локальной странице.')
    b.activate(btn)
    for i in range(25):
        if any(name(x)=='Проверка выполнена' for x in lines(b.tree())):
            return
        time.sleep(.15)
    raise Halt('Chrome не подтвердил нажатие в локальном тесте. До IMDb скрипт не дошёл.')


def safe(val):
    s=str(val)
    return "'"+s if s.startswith(('=','+','-','@','\t','\r')) else s


def requested_stop():
    if os.name=='nt' and sys.stdin.isatty():
        import msvcrt
        while msvcrt.kbhit():
            if msvcrt.getwch().lower() in ('q','й','\x1b'):
                return True
    return False


KP_SITE='https://www.kinopoisk.ru'
MY_WL=SITE+'/list/watchlist/'
FILM='Фильм'
SHOW='Сериал'
YEAR_RE=re.compile(r'(?<!\d)(?:18[89]|19\d|20\d)\d(?!\d)')
TITLE_ID=re.compile(r'tt[0-9]{7,9}')
SERIES_RE=re.compile(r'(?:TV (?:Mini[- ]?)?Series|Mini[- ]?Series|сериал|мини-сериал)',re.I)
NOT_MOVIE=re.compile(r'(?:Episode|Podcast|Video Game|Music Video|эпизод|подкаст|видеоигра|^S\d+\.E\d+)',re.I)


@dataclass(frozen=True)
class Entry:
    kp: str
    title: str
    year: str
    kind: str
    score: int|None=None

    @property
    def url(self):
        return KP_SITE+('/series/' if self.kind==SHOW else '/film/')+self.kp+'/'


def read_view(b,expression):
    # Только фиксированные выражения, без подстановки имён, URL или данных пользователя.
    r=b.cmd('Runtime.evaluate',expression=expression,returnByValue=True)
    if r.get('exceptionDetails') or 'value' not in r.get('result',{}):
        raise BrowserError('Не удалось прочитать страницу. Повтори проверку после загрузки.')
    return r['result']['value']


KP_ORIGINAL=r"""(() => {
    const h=document.querySelector('h1');
    const near=h?.parentElement?.parentElement;
    const original=near?.querySelector('[class*="originalTitle"],[itemprop="alternativeHeadline"]');
    const links=Array.from(near?.querySelectorAll('a[href*="imdb.com/title/tt"]')||[])
      .filter(a=>a.getClientRects().length && !a.closest('li') &&
        /\bIMDb\b/i.test([a.innerText,a.title,a.getAttribute('aria-label')].join(' '))).map(a=>a.href);
    return [h?.innerText||'',original?.innerText||h?.nextElementSibling?.innerText||'',links];
})()"""
SEARCH_VIEW=r"""(() => {
    const main=document.querySelector('[data-testid="find-results-section-title"]')||document.querySelector('main')||document;
    const hits=new Map();
    for (const a of main.querySelectorAll('a[href*="/title/tt"]')){
      const box=a.closest('[data-testid="find-result-item"],.ipc-metadata-list-summary-item')||
        a.closest('li,article')||a.parentElement;
      if(!box||!a.getClientRects().length||a.closest('aside,nav'))continue;
      const id=new URL(a.href).pathname.match(/\/title\/(tt\d+)\/?$/)?.[1];
      if(!id)continue;
      const same=Array.from(box.querySelectorAll('a[href*="/title/tt"]')).filter(
        n=>new URL(n.href).pathname.match(/\/title\/(tt\d+)\/?$/)?.[1]===id);
      const text=same.find(n=>n.getClientRects().length&&n.innerText.trim());
      const label=text?.innerText.trim()||a.querySelector('img')?.alt?.trim()||a.getAttribute('aria-label')||'';
      const facts=Array.from(box.querySelectorAll('.ipc-metadata-list-summary-item__li,[data-testid*="metadata"],time'))
        .filter(n=>n.getClientRects().length).map(n=>n.innerText.trim()).filter(Boolean);
      const body=box.innerText.trim(),offset=body.indexOf(label);
      const tail=body.slice(offset<0?0:offset+label.length).trim().split(/\n(?:Rate|Mark as watched)/)[0];
      const meta=facts.some(s=>/\b(?:18|19|20)\d{2}\b/.test(s))?facts.join(' · '):tail;
      const quality=(text?4:label?1:0)+(/\d{4}/.test(meta)?2:0);
      if(!hits.has(id)||quality>hits.get(id).quality)hits.set(id,{quality,row:[a.href,label,meta.slice(0,220)]});
      if(hits.size>=30)break;
    }
    const rows=Array.from(hits.values(),v=>v.row);
    return {rows,empty:/no results|no matches|nothing found|нет результатов/i.test(main.innerText)};
})()"""
AKA_VIEW=r"""(() => {
    const main=document.querySelector('main')||document;
    const h=Array.from(main.querySelectorAll('h2,h3')).find(
      n=>/^also known as(?:\s*\(aka\))?(?:\s*\(?\d+\)?)?$/i.test(n.innerText.trim()));
    const section=h?.closest('section')||main.querySelector('[data-testid="sub-section-akas"]');
    if(!section)return null;
    const titles=[];
    for (const li of section.querySelectorAll('li')) {
      if(!li.getClientRects().length || li.parentElement?.closest('li'))continue;
      const entries=Array.from(li.querySelectorAll('li,.ipc-metadata-list-item__list-content-item'))
        .filter(n=>n.getClientRects().length).map(n=>n.innerText.trim()).filter(Boolean);
      const fields=li.innerText.split('\n').map(s=>s.trim()).filter(Boolean);
      if(entries.length)titles.push(...entries);
      else if(fields.length>=2)titles.push(fields[1]);
    }
    return titles;
})()"""


SOURCE_PATH={'watchlist':'planned-to-watch','ratings':'voted-watched','watched':'voted-watched'}
SOURCE_NAME={'watchlist':'Буду смотреть','ratings':'Оценки и просмотры','watched':'Оценки и просмотры'}
DEST_NAME={'watchlist':'Watchlist','ratings':'Your Ratings','watched':'Your watch history'}
DEST_PATH={'watchlist':'watchlist','ratings':'ratings','watched':'watchhistory'}
EXISTING={'watchlist':'уже в списке','ratings':'совпадает','watched':'уже просмотрено'}
WAIT_HISTORY='ожидает истории'
HISTORY_STAGE='подтверждение ID в Your watch history'
KP_ACCOUNT=r"""(() => {
    // В основном блоке могут быть десятки карточек «Вы можете их знать».
    // Ссылки и кнопки подписки в них ничего не говорят об активном аккаунте.
    const cards='article,aside,li,[role=listitem],[role=list]';
    const headers=Array.from(document.querySelectorAll('header,[role=banner]'))
      .filter(h=>!h.closest(cards));
    const links=headers.flatMap(h=>Array.from(h.querySelectorAll('a[href]'),a=>a.href));
    const visible=b=>b.getClientRects().length>0;
    const buttons=Array.from(document.querySelectorAll('button,[role=button]')).filter(visible);
    const guest=buttons.some(b=>(b.innerText?.trim()||b.getAttribute('aria-label'))==='Войти');
    const main=document.querySelector('main,[role=main]')||document.body;
    const labels=new Set(['Изменить фон','Изменить профиль','Редактировать профиль']);
    const own=Array.from(main?.querySelectorAll('button,[role=button],[aria-label],[title]')||[])
      .some(b=>!b.closest(cards+',header,[role=banner],nav,[role=navigation]') &&
        [b.getAttribute('aria-label'),b.getAttribute('title'),b.innerText].some(t=>labels.has(t?.trim())) && visible(b));
    const profile=!!main?.querySelector('a[href*="/movies/voted-watched"],a[href*="/movies/planned-to-watch"]');
    return {links,guest,own,header:headers.length>0,profile};
})()"""
KP_PAGE_JS=r"""(onlyCounts => {
    const main=document.querySelector('main,[role=main]')||document.body;
    const visible=n=>!!n?.getClientRects?.().length;
    const text=n=>(n?.innerText||'').trim();
    const links=[],counters=new Set();
    const heads=Array.from(document.querySelectorAll('h1,h2,[role=heading]')).filter(visible).map(text);
    const section=/^(Оценки и просмотры|Мои оценки|Оценки|Буду смотреть|Смотреть позже)(?:\s*\(?[\d\s]+\)?)?$/i;
    const heading=heads.find(s=>section.test(s.replace(/\s+/g,' ')))||
      text(main).split('\n').map(s=>s.trim()).find(s=>/^(Оценки и просмотры|Мои оценки)$/i.test(s))||heads[0]||'';
    const status=performance.getEntriesByType('navigation')[0]?.responseStatus||0;
    const apiLimit=performance.getEntriesByType('resource').some(r=>
      r.responseStatus===429 && ['fetch','xmlhttprequest'].includes(r.initiatorType) &&
      /^https:\/\/(?:[\w-]+\.)*kinopoisk\.ru\//i.test(r.name));
    const notice=document.title+'\n'+heading+(section.test(heading.replace(/\s+/g,' '))?'':'\n'+text(main).slice(0,380));
    const challenge=/я не робот|подтвердите,? что вы (?:не робот|человек)|проверка безопасности|verify you are human/i.test(notice) ||
      Array.from(document.querySelectorAll('form[action*="captcha"],iframe[src*="captcha"]'))
        .some(n=>visible(n)&&n.offsetWidth>50&&n.offsetHeight>30);
    const limited=/слишком много запросов|too many requests|превышен лимит запросов/i.test(notice);
    const denied=/доступ (?:временно )?(?:ограничен|запрещ[её]н)|access denied/i.test(notice);
    if(onlyCounts==='status')return {heading,page:document.title,status,challenge,limited,denied,apiLimit};
    function tabText(node){
        const parts=Array.from(node.childNodes,n=>n.nodeType===3?n.textContent:visible(n)?text(n):'');
        return parts.join(' ').trim();
    }
    for (const node of main?.querySelectorAll('button,[role=tab],span,div,strong,p')||[]){
        if(node.closest('a[href]')&&!node.matches('[role=tab]'))continue;
        const label=(node.textContent||'').trim();
        if(label.length>100||!/^все(?:\s|\d|\(|$)/i.test(label)||!visible(node))continue;
        const full=tabText(node);
        if(/\d/.test(full))counters.add(full);
    }
    let posters=0;
    for (const a of main?.querySelectorAll('a[href]')||[]){
        if(!(a instanceof HTMLAnchorElement))continue;
        let url;
        try {url=new URL(a.href);} catch {continue;}
        const title=/^\/(film|series)\/\d+\/?$/.test(url.pathname);
        if(onlyCounts&&title)continue;
        if(!title&&!url.pathname.includes('/movies/')){
            if(visible(a)&&/^все(?:\s|\d|\(|$)/i.test(text(a)))counters.add(tabText(a));
            continue;
        }
        if(!visible(a)&&!a.querySelector('img')&&!text(a))continue;
        const poster=title && a.querySelector('img,picture,[class*="poster" i]');
        let mark=null;
        if(poster){
            posters++;
            const parent=a.parentElement;
            const anchors=Array.from(parent.querySelectorAll('a[href]'));
            const single=anchors.length===1;
            const sameFilm=anchors.every(n=>n.origin===url.origin&&n.pathname.replace(/\/$/,'')===url.pathname.replace(/\/$/,''));
            const box=sameFilm?parent:a;
            const badges=Array.from(box.querySelectorAll(
                '[class*="_rating__"],[class*="userRating" i],[class*="personalRating" i],[aria-label^="Ваша оценка" i],[aria-label^="Моя оценка" i]'
            )).filter(visible);
            const marks=new Set(badges.map(n=>n.getAttribute('aria-label')||text(n)).filter(Boolean));
            if(marks.size===1)mark=Array.from(marks)[0];
            else if(single&&!badges.length){
                const raw=text(parent);
                if(!raw||raw!==text(a)||!/^\d+$/.test(raw))mark=raw;
            }
        }
        const label=!title&&/^все/i.test(text(a))?tabText(a):text(a);
        links.push([a.href,label,poster?.alt||poster?.querySelector?.('img')?.alt||'',mark]);
    }
    return {heading,page:document.title,links,counters:Array.from(counters),status,posters,
            challenge,limited,denied,apiLimit};
})"""
KP_VIEW=KP_PAGE_JS+'(false)'
KP_WATCH_COUNT=KP_PAGE_JS+'(true)'
KP_PROFILE_STATUS=KP_PAGE_JS+"('status')"


def counter_values(label):
    """Раскладка вкладки «Все» может меняться. Не берём числа из соседних вкладок."""
    label=clean(label)
    m=re.fullmatch(r'Все\s*[·:•]?\s*[(]?(\d{1,3}(?: \d{3})*|\d+)[)]?'
                   r'(?:\s*(?:фильм\w*(?: и сериал\w*)?|сериал\w*|запис\w*|тайтл\w*))?'
                   r'(?:\s*[·,•]?\s*[(]?\s*(?:(?<!\d)(\d[\d ]*)\s+просмотрен[аоы]?|'
                   r'просмотрен[аоы]?\s*:?\s*(\d[\d ]*))\s*[)]?)?',label,re.I)
    if not m:
        return None
    watched=m[2] or m[3]
    return int(m[1].replace(' ','')),int(watched.replace(' ','')) if watched else None


def check_kp_response(view):
    status=view.get('status') or 0
    if status==429 or view.get('limited'):
        raise Halt('Кинопоиск ограничил частоту запросов'+(' (HTTP 429)' if status==429 else '')+
                   '. Остановлено без повтора. Подожди перед следующим запуском.')
    if view.get('challenge') or re.search('captcha|не робот|проверка безопасности',
                                         view.get('heading','')+' '+view.get('page',''),re.I):
        raise Halt('Кинопоиск показывает проверку «Я не робот». Пройди её на сайте перед повторным запуском.')
    if status in (401,403) or view.get('denied'):
        raise Halt('Кинопоиск не разрешил доступ'+(f' (HTTP {status})' if status in (401,403) else '')+
                   '. Проверь вход и доступ к профилю.')
    if status>=400:
        raise Halt(f'Страница Кинопоиска вернула HTTP {status}. Сбор остановлен без повтора.')


def page_details(view):
    # В диагностике нет названий, URL, содержимого страниц и данных входа.
    links=view.get('links',[])
    cards={m[1] for href,*_ in links if (m:=re.fullmatch(r'/(?:film|series)/(\d+)/?',urlsplit(href).path))}
    return (f'HTTP {view.get("status") or "неизвестен"}, карточек {len(cards)}, '
            f'постеров {view.get("posters","?")}, счётчиков «Все» '
            f'{sum(bool(counter_values(s)) for s in [*view.get("counters",[]),*(r[1] for r in links)])}'
            +(', запрос данных вернул HTTP 429' if view.get('apiLimit') else ''))


def kp_id(url):
    p=urlsplit(url)
    if p.scheme=='https' and p.netloc in {'www.kinopoisk.ru','kinopoisk.ru'}:
        m=re.fullmatch(r'/user/([1-9][0-9]{0,14})(?:/movies/(?:voted-watched|planned-to-watch))?/?',p.path)
        if m:
            return m[1]
    return None


def detect_source(url,view):
    if view.get('guest'):
        raise Halt('Войди через Яндекс в открытом окне Кинопоиска.')
    header={kp_id(href) for href in view.get('links',[])}-{None}
    shown=kp_id(url)
    if len(header)>1:
        raise Halt('В шапке Кинопоиска ссылки на разные аккаунты. Открой свой профиль через аватар.')
    if shown and header and shown not in header:
        raise Halt('Открыт другой профиль. Выбери свой профиль через аватар.')
    if header:
        return next(iter(header))
    if shown and owner_evidence(view):
        return shown
    raise Halt('Открой свой профиль через аватар Кинопоиска и введи ready ещё раз.')


def owner_evidence(view):
    """Адрес публичного профиля сам по себе не подтверждает вход."""
    return any(kp_id(link) for link in view.get('links',[])) or bool(
        view.get('own') and view.get('profile') and view.get('header'))


def discover_source(b,*,automatic=False,existing=()):
    current=b.url()
    if not kp_id(current):
        pages=[p for p in b.pages() if kp_id(p['url']) and p['targetId'] not in existing]
        if len(pages)==1 and pages[0]['targetId']!=b.target:
            b.attach(pages[0]['targetId'])
            current=b.url()
    p=urlsplit(current)
    if p.scheme!='https' or p.netloc not in ('www.kinopoisk.ru','kinopoisk.ru'):
        raise Halt('Закончи вход и открой свой профиль на www.kinopoisk.ru.')
    view=read_view(b,KP_ACCOUNT)
    if b.url()!=current:
        raise Halt('Кинопоиск ещё открывает профиль.')
    if automatic and not owner_evidence(view):
        raise Halt('Жду ссылку на аккаунт или кнопки владельца профиля.')
    return detect_source(current,view)


@dataclass
class ProfileRedirect:
    """Дожидаемся перехода с /user/<id>/ и только один раз возвращаемся в нужный раздел."""
    owner: str
    destination: str
    label: str
    polls: int=0
    retried: bool=False

    def observe(self,b,current,log):
        shown=kp_id(current)
        if shown and shown!=self.owner:
            raise Halt('Открыт другой профиль Кинопоиска. Переход отменён.')
        if not shown or urlsplit(current).path.rstrip('/')!=f'/user/{self.owner}':
            self.polls=0
            return None
        # После Page.navigate браузер некоторое время может показывать прежний адрес.
        self.polls+=1
        if self.polls<4:
            return f'Открыт профиль. Жду перехода в «{self.label}».'
        try:
            status=read_view(b,KP_PROFILE_STATUS)
            check_kp_response(status)
            if status.get('apiLimit'):
                raise Halt('Кинопоиск вернул HTTP 429. Повторного перехода не будет.')
            account=read_view(b,KP_ACCOUNT)
        except BrowserError:
            if b.closed or b.url()==current:
                raise
            self.polls=0
            return 'Кинопоиск меняет страницу.'
        if b.url()!=current:
            self.polls=0
            return 'Кинопоиск меняет страницу.'
        if account.get('guest') or not owner_evidence(account):
            if self.polls>=15:
                raise Halt('Не подтверждён вход в Кинопоиск. Открой свой профиль через аватар и повтори команду.')
            return 'Открыт профиль. Жду подтверждения входа в Кинопоиск.'
        if detect_source(current,account)!=self.owner:
            raise Halt('Сменился аккаунт Кинопоиска. Переход отменён.')
        if self.retried:
            if self.polls>=9:
                raise Halt(f'Кинопоиск снова вернул в профиль вместо «{self.label}». '
                           'Проверь доступ к разделу и повтори команду.')
            return f'Жду открытия «{self.label}» после повторного перехода.'
        self.retried=True
        self.polls=0
        log(f'Кинопоиск открыл профиль. Перехожу в «{self.label}».')
        # Адрес построен из проверенного ID и параметров сканирования, не из ссылок страницы.
        b.go(self.destination)
        return f'Открываю «{self.label}».'


@dataclass(frozen=True)
class Source:
    owner: str
    mode: str
    exclude_viewed: bool=False

    def __post_init__(self):
        if not re.fullmatch('[1-9][0-9]{0,14}',self.owner) or self.mode not in SOURCE_PATH:
            raise Halt('Не удалось определить раздел Кинопоиска.')
        if self.exclude_viewed and self.mode!='watched':
            raise Halt('Фильтр доступен только при сверке просмотров.')

    @property
    def url(self):
        return f'{KP_SITE}/user/{self.owner}/movies/{SOURCE_PATH[self.mode]}/'+(
            '?b=exclude_viewed' if self.exclude_viewed else '')

    def page(self,href):
        p=urlsplit(href)
        if kp_id(href)!=self.owner or p.path.rstrip('/')!=urlsplit(self.url).path.rstrip('/'):
            return None
        q=parse_qs(p.query,keep_blank_values=True)
        if self.exclude_viewed and q.pop('b',[])!=['exclude_viewed']:
            return None
        if any(k not in ('page','utm_source','utm_medium','utm_campaign','from','sort','order','direction') for k in q):
            return None
        n=q.get('page',['1'])
        return int(n[0]) if len(n)==1 and re.fullmatch('[1-9][0-9]{0,5}',n[0]) else None

    def read_counts(self,view,page):
        check_kp_response(view)
        heading=re.sub(r'\s*\(?[\d ]+\)?$','',clean(view['heading']).lower())
        valid={'ratings':{'оценки и просмотры','мои оценки','оценки'},
               'watchlist':{'буду смотреть','смотреть позже'}}
        if heading not in valid['ratings' if self.mode=='watched' else self.mode]:
            raise NotReady('Не найден заголовок раздела «'+SOURCE_NAME[self.mode]+'».')
        counts={value for href,text,*_ in view['links']
                if self.page(href) in (1,page) and (value:=counter_values(text))}
        if not counts:
            counts={value for text in view.get('counters',[]) if (value:=counter_values(text))}
        if not counts:
            raise NotReady('Не удалось прочитать число записей во вкладке «Все».')
        totals={t for t,_ in counts}
        viewed_values={n for _,n in counts if n is not None}
        if len(totals)!=1 or len(viewed_values)>1:
            raise NotReady('Счётчики «Все» на странице не совпадают.')
        count=totals.pop()
        viewed=next(iter(viewed_values),None)
        if viewed is not None and viewed>count:
            raise NotReady('Число просмотров превышает размер раздела.')
        return count,viewed

    def parse(self,view,page,*,uncertain=None):
        count,viewed=self.read_counts(view,page)
        cards={}
        more=False
        for href,text,alt,poster_text in view['links']:
            pm=self.page(href)
            if pm==page+1:
                more=True
            match=re.fullmatch(r'https://(?:www\.)?kinopoisk\.ru/(film|series)/([0-9]{1,10})/?(?:[?#].*)?',href)
            if not match:
                continue
            kind=SHOW if match[1]=='series' else FILM
            item=cards.setdefault(match[2],{'kind':kind,'marks':set(),'year':'','title':''})
            if item['kind']!=kind:
                raise Halt('Кинопоиск вернул разные типы для одной записи.')
            fields=[clean(s) for s in text.splitlines() if clean(s)]
            year=YEAR_RE.search(' '.join(fields[1:3]))
            if fields and year:
                item.update(title=fields[0],year=year[0])
            elif alt and not item['title']:
                parts=re.match(r'(.+?)(?:\.\s+|,\s*|\s+\()((?:18|19|20)[0-9]{2})(?:\D|$)',clean(alt))
                if parts:
                    item.update(title=parts[1],year=parts[2])
            elif fields and not item['title']:
                item['title']=fields[0]
            # Только число на постере самого фильма. Заголовок, год,
            # средние рейтинги и соседние карточки не являются личным баллом.
            if self.mode=='ratings' and poster_text is not None:
                mark=clean(poster_text)
                tagged=re.fullmatch(r'(?:Ваша|Моя) оценка\s*[:·]?\s*(10|[1-9])(?:\s*/\s*10)?',mark,re.I)
                if tagged:
                    mark=tagged[1]
                if mark and not re.fullmatch(r'(?:10|[1-9])',mark):
                    if uncertain is None:
                        raise NotReady('Не распознана личная оценка на постере.')
                    uncertain.add(match[2])
                    continue
                item['marks'].add(int(mark) if mark else None)
        rows=[]
        for ident,d in cards.items():
            if not d['title']:
                raise NotReady('Не удалось прочитать название одной из карточек.')
            if self.mode=='ratings' and len(d['marks'])!=1:
                if uncertain is None or d['marks']:
                    raise NotReady('Не удалось однозначно определить оценку на постере.')
                uncertain.add(ident)
            if uncertain is not None and ident in uncertain:
                d['marks'].clear()
            rows.append(Entry(ident,d['title'],d['year'],d['kind'],next(iter(d['marks']),None)))
        if count and not rows:
            raise NotReady('Счётчик доступен, но ссылки на фильмы ещё не найдены.')
        return count,rows,more,viewed

    def collect(self,b,log=print,stop=requested_stop,sleep=time.sleep):
        if self.mode=='watched':
            return self.collect_watched(b,log,stop,sleep)
        values=self.collect_all(b,log,stop,sleep)
        if self.mode=='ratings':
            total=len(values)
            values=[x for x in values if x.score is not None]
            log(f'Личных оценок {len(values)}. Без оценки пропущено {total-len(values)}.')
        return values

    def collect_watched(self,b,log,stop,sleep):
        """«Все» за вычетом «Скрыть просмотренные». Балл сам по себе не доказывает просмотр."""
        if self.mode!='watched' or self.exclude_viewed:
            raise Halt('Нужен полный раздел «Оценки и просмотры».')
        b.cmd('Network.setCacheDisabled',cacheDisabled=True)
        try:
            rows,viewed=self._read_pages(b,log,stop,sleep,verify_owner=True)
            return self.select_watched(rows,viewed,b,log,stop,sleep)
        finally:
            if not b.closed:
                b.cmd('Network.setCacheDisabled',cacheDisabled=False)

    def select_watched(self,rows,viewed,b,log,stop,sleep):
        if viewed is not None and viewed>len(rows):
            raise Halt('Число просмотров превышает размер раздела. Повтори сбор.')
        if not rows or viewed==len(rows):
            return rows
        log('Сверяю ID с фильтром «Скрыть просмотренные».')
        other=Source(self.owner,'watched',exclude_viewed=True)
        unwatched,left=other._read_pages(b,log,stop,sleep,verify_owner=True)
        if left or not set(unwatched).issubset(rows):
            raise Halt('Фильтр Кинопоиска вернул несовместимые карточки. Повтори сбор.')
        excluded={x.kp for x in unwatched}
        watched=[x for x in rows if x.kp not in excluded]
        if len(watched)!=(viewed or 0):
            raise Halt(f'Просмотрено по счётчику · {viewed if viewed is not None else "нет данных"}, '
                       f'по фильтру · {len(watched)}. Перенос остановлен.')
        log(f'Из {len(rows)} записей просмотрено {len(watched)}. Без отметки · {len(excluded)}.')
        return watched

    def collect_all(self,b,log,stop,sleep,*,verify_owner=False):
        return self._read_pages(b,log,stop,sleep,verify_owner=verify_owner)[0]

    def _read_pages(self,b,log,stop,sleep,*,verify_owner,uncertain=None,reuse_first=False):
        entries={}
        total=expected=None
        for page in range(1,100001):
            if stop():
                raise KeyboardInterrupt
            sep='&' if self.exclude_viewed else '?'
            url=self.url+(sep+'page='+str(page) if page>1 else '')
            nav=ProfileRedirect(self.owner,url,SOURCE_NAME[self.mode])
            # При повторном scan на первой странице уже проверили вход.
            if not (reuse_first and page==1 and b.url()==url):
                b.go(url)
            last=None
            view={}
            reason='Данные страницы не получены.'
            for attempt in range(50):
                if stop():
                    raise KeyboardInterrupt
                try:
                    current=b.url()
                    if 'captcha' in current.lower():
                        raise Halt('Кинопоиск открыл проверку «Я не робот». Автоматических повторов не будет.')
                    if urlsplit(current).hostname in ('passport.yandex.ru','id.yandex.ru','passport.yandex.com'):
                        raise Halt('Кинопоиск перенаправил на вход в Яндекс. Проверь авторизацию.')
                    waiting=nav.observe(b,current,log)
                    if self.page(current)!=page:
                        last=None
                        view={}
                        if waiting:
                            raise NotReady(waiting)
                        if urlsplit(current).netloc in ('www.kinopoisk.ru','kinopoisk.ru'):
                            view=read_view(b,KP_VIEW)
                            check_kp_response(view)
                        raise NotReady('Адрес не совпадает с разделом. Проверь «Все» и отсутствие фильтров.')
                    view=read_view(b,KP_VIEW)
                    pending=set() if uncertain is not None else None
                    result=self.parse(view,page,uncertain=pending)
                    count,rows,more,viewed=result
                    if (result,pending)!=last or (not count and attempt<6):
                        last=(result,pending)
                        raise NotReady('Карточки или счётчик ещё меняются.')
                    if pending and attempt<6:
                        raise NotReady('Ожидаю загрузку личных оценок на постерах.')
                    if any(x.kp in entries for x in rows):
                        raise NotReady('Карточки повторяются на нескольких страницах.')
                    if self.page(b.url())!=page:
                        raise NotReady('Во время чтения сменился адрес.')
                    if not more and len(entries)+len(rows)<count and attempt<10:
                        raise NotReady('Не найдена ссылка на следующую страницу.')
                    if verify_owner:
                        account=read_view(b,KP_ACCOUNT)
                        if account.get('guest'):
                            raise Halt('Не подтверждён вход в Кинопоиск.')
                        if not owner_evidence(account):
                            raise NotReady('Не удалось подтвердить владельца списка на странице.')
                        if detect_source(b.url(),account)!=self.owner or self.page(b.url())!=page:
                            raise Halt('Профиль Кинопоиска изменился при сверке.')
                    if pending:
                        uncertain.update(pending)
                    break
                except NotReady as exc:
                    reason=str(exc) or 'Данные ещё загружаются.'
                    if view.get('apiLimit') and attempt>=2:
                        raise Halt('Запрос данных Кинопоиска вернул HTTP 429. Повторять сканирование сейчас не стоит.')
                    if attempt in (9,29):
                        log(f'Страница {page} · {reason} {page_details(view)}.')
                    sleep(.45)
            else:
                raise Halt(f'Страница {page} · {reason} {page_details(view)}.')
            if total is not None and (count!=total or self.mode!='watchlist' and viewed!=expected):
                raise Halt('Состав библиотеки изменился во время чтения. Повтори сбор.')
            if verify_owner and any(x.kp in entries for x in rows):
                raise Halt('Повтор карточки на разных страницах. Сверка прервана.')
            total,expected=count,viewed
            entries.update({x.kp:x for x in rows})
            log(f'Кинопоиск · страница {page} · {len(entries)} из {count}')
            if len(entries)==total and not more:
                return list(reversed(entries.values())),expected
            if len(entries)>=total or not more:
                break
            sleep(.6)
        raise Halt(f'Список неполный ({len(entries)} из {total}). Сверка невозможна.')


KP_HISTORY=r"""(() => {
    const status=performance.getEntriesByType('navigation')[0]?.responseStatus||0;
    if(status>=400)return {status};
    const text=document.body?.innerText || '';
    const match=text.match(/История оценок\s*\(([\d\s]+)\)/i);
    return match ? Number(match[1].replace(/\s/g,'')) : null;
})()"""

KP_HISTORY_IDS=r"""(() => {
    const root=document.querySelector('.profileFilmsList,#itemList,.historyList,main,[role=main]')||document.body;
    const ids=new Set();
    for (const a of root.querySelectorAll('a[href]')){
        if(!a.getClientRects().length||a.closest('header,nav,aside,footer'))continue;
        if(!/^https:\/\/(?:www\.)?kinopoisk\.ru$/.test(a.origin))continue;
        const m=a.pathname.match(/^\/(?:film|series)\/(\d{1,10})\/?$/);
        if(m)ids.add(m[1]);
    }
    return Array.from(ids);
})()"""


def rating_snapshot(b,source,log,stop,sleep):
    """Сверяем баллы по ID на всех страницах и проверяем их число по истории оценок."""
    if source.mode!='ratings':
        raise Halt('Нужен раздел оценок Кинопоиска.')
    log('Проверяю библиотеку Кинопоиска. Это чтение без изменений.')
    uncertain=set()
    b.cmd('Network.setCacheDisabled',cacheDisabled=True)
    try:
        rows,_=source._read_pages(b,log,stop,sleep,verify_owner=True,uncertain=uncertain)
    finally:
        if not b.closed:
            b.cmd('Network.setCacheDisabled',cacheDisabled=False)
    if uncertain:
        rows=recover_scores(b,source,rows,uncertain,log,stop,sleep)
    scores={x.kp:x.score for x in rows if x.score is not None}
    log(f'«Оценки и просмотры» · всего {len(rows)}, с баллом {len(scores)}, без балла {len(rows)-len(scores)}.')
    if not uncertain:
        count=live_count(b,source,False,sleep,stop=stop)
        if count!=len(scores):
            raise Halt(f'В истории {count} оценок, в списке {len(scores)}. Дождись обновления данных.')
        log(f'Число личных оценок подтверждено историей · {count}.')
    return scores


def atom_text(path,body):
    temp=path.with_suffix(path.suffix+'.tmp')
    temp.write_text(body,encoding='utf-8-sig',newline='')
    try:
        temp.replace(path)
    except PermissionError:
        raise Halt('Закрой '+path.name+' в Excel и повтори запуск.') from None


def save_table(path,header,rows):
    buf=io.StringIO(newline='')
    w=csv.writer(buf,delimiter=';')
    w.writerow(header)
    for row in rows:
        w.writerow([safe(x) for x in row])
    atom_text(path,buf.getvalue())


@dataclass(frozen=True)
class Library:
    """Единственный источник очередей для одного локального профиля."""
    owner: str
    scanned: str
    rows: tuple
    watched: frozenset
    planned: tuple

    def __post_init__(self):
        Source(self.owner,'ratings')
        datetime.fromisoformat(self.scanned)
        known={}
        for group in (self.rows,self.planned):
            unique=set()
            for x in group:
                plain=replace(x,score=None)
                if (not re.fullmatch(r'[0-9]{1,10}',x.kp) or x.kp in unique or
                        not isinstance(x.title,str) or not x.title.strip() or x.kind not in (FILM,SHOW) or
                        not isinstance(x.year,str) or x.year and not YEAR_RE.fullmatch(x.year) or
                        x.score is not None and (type(x.score)!=int or not 1<=x.score<=10) or
                        known.setdefault(x.kp,plain)!=plain):
                    raise ValueError('Некорректная или повторная запись в таблице Кинопоиска.')
                unique.add(x.kp)
        if not self.watched.issubset(x.kp for x in self.rows) or any(x.score is not None for x in self.planned):
            raise ValueError('Несогласованные разделы Кинопоиска.')

    def items(self,cmd):
        if cmd.action=='clear-watched':
            return [x for x in self.rows if x.kp in self.watched]
        if cmd.mode=='watchlist':
            return list(self.planned)
        if cmd.mode=='watched':
            return [replace(x,score=None) for x in self.rows if x.kp in self.watched]
        return [x for x in self.rows if x.score is not None]

    def removed(self,action,ids):
        if action=='clear-watchlist':
            return replace(self,planned=tuple(x for x in self.planned if x.kp not in ids))
        if action=='clear-ratings':
            return replace(self,rows=tuple(replace(x,score=None) if x.kp in ids else x for x in self.rows
                                           if x.kp not in ids or x.kp in self.watched))
        if action!='clear-watched' or any(x.score is not None and x.kp in ids for x in self.rows):
            raise Halt('Нельзя убрать просмотр с действующей оценкой.')
        return replace(self,rows=tuple(x for x in self.rows if x.kp not in ids),watched=self.watched-ids)

    def describe(self,home):
        print(f'Кинопоиск · {KP_SITE}/user/{self.owner}/ · сканирование {self.scanned}')
        print(f'Оценки и просмотры · {len(self.rows)}. С баллом · {sum(x.score is not None for x in self.rows)}. '
              f'Просмотрено · {len(self.watched)}. Буду смотреть · {len(self.planned)}.')
        print('Таблица · '+str(home/'library.csv')+' · для обновления введи scan.')

    def export(self,home):
        by_id={x.kp:x for x in self.rows}
        planned={x.kp for x in self.planned}
        for x in self.planned:
            by_id.setdefault(x.kp,x)
        try:
            save_table(home/'library.csv',('ID КП','Название','Год','Тип','Оценка КП','Просмотрено',
                       'Буду смотреть','Кинопоиск'),[(x.kp,x.title,x.year,x.kind,x.score or '',
                       'да' if x.kp in self.watched else 'нет','да' if x.kp in planned else 'нет',x.url)
                       for x in by_id.values()])
        except (Halt,OSError) as exc:
            print('Данные сохранены, но CSV не обновился. Закрой файл и введи library. '+str(exc))

    def save(self,home):
        data=dict(version=1,owner=self.owner,scanned=self.scanned,rows=[vars(x) for x in self.rows],
                  watched=sorted(self.watched),planned=[vars(x) for x in self.planned])
        data['sha256']=RatingChecks.digest(data)
        atom_text(home/'library.json',json.dumps(data,ensure_ascii=False))
        self.export(home)

    @classmethod
    def load(cls,home):
        path=home/'library.json'
        if not path.is_file():
            raise Halt('Таблицы Кинопоиска ещё нет. Сначала введи scan.')
        try:
            data=json.loads(path.read_text(encoding='utf-8-sig'))
            if data.pop('sha256')!=RatingChecks.digest(data) or data['version']!=1:
                raise ValueError
            return cls(data['owner'],data['scanned'],tuple(Entry(**x) for x in data['rows']),
                       frozenset(data['watched']),tuple(Entry(**x) for x in data['planned']))
        except (ValueError,TypeError,KeyError,AttributeError,Halt):
            raise Halt('Таблица повреждена. Введи scan, чтобы получить новую копию.') from None


def scan_library(b,home,owner,*,log=print,stop=requested_stop,sleep=time.sleep,reuse_first=False):
    def record(line):
        try:
            with (home/'scan.log').open('a',encoding='utf-8') as f:
                f.write(f'{datetime.now():%Y-%m-%d %H:%M:%S}  {line}\n')
        except OSError:
            pass

    def progress(line):
        log(line)
        record(line)

    try:
        lib=_scan_library(b,owner,progress,stop,sleep,reuse_first=reuse_first)
    except Halt as exc:
        # Здесь только сообщения проверок, без сырых исключений браузера и содержимого DOM.
        record('Остановлено · '+str(exc))
        raise
    if stop():
        raise KeyboardInterrupt
    # До этого места предыдущая успешная выгрузка остаётся целой.
    lib.save(home)
    record('Таблица сохранена.')
    lib.describe(home)
    return lib


def _scan_library(b,owner,log,stop,sleep,*,reuse_first=False):
    source=Source(owner,'ratings')
    uncertain=set()
    log('Собираю «Оценки и просмотры» за один проход.')
    b.cmd('Network.setCacheDisabled',cacheDisabled=True)
    try:
        rows,count=source._read_pages(b,log,stop,sleep,verify_owner=True,uncertain=uncertain,
                                      reuse_first=reuse_first)
        plain=[replace(x,score=None) for x in rows]
        watched=source.select_watched(plain,count,b,log,stop,sleep)
        log('Собираю «Буду смотреть».')
        planned=Source(owner,'watchlist').collect_all(b,log,stop,sleep,verify_owner=True)
        if stop():
            raise KeyboardInterrupt
    finally:
        if not b.closed:
            b.cmd('Network.setCacheDisabled',cacheDisabled=False)
    if uncertain:
        rows=recover_scores(b,source,rows,uncertain,log,stop,sleep)
    return Library(owner,datetime.now().isoformat(' ',timespec='seconds'),tuple(rows),
                   frozenset(x.kp for x in watched),tuple(planned))


def catalog_rows(raw):
    """Запрашиваем стандартный SPARQL JSON. Старый WDQS мог отвечать XML даже на format=csv."""
    prefix=raw[:512].removeprefix(b'\xef\xbb\xbf').lstrip()
    if prefix.startswith(b'{'):
        doc=json.loads(raw)
        try:
            variables=doc['head']['vars']
            bindings=doc['results']['bindings']
            if (not isinstance(variables,list) or sorted(variables)!=['imdb','kp']
                    or not isinstance(bindings,list)):
                raise ValueError('Неверный JSON')
            for row in bindings:
                yield row['kp']['value'],row['imdb']['value']
        except (TypeError,KeyError):
            raise ValueError('Неверный JSON') from None
        return
    if prefix.startswith((b'<?xml',b'<sparql')):
        if b'<!DOCTYPE' in raw or b'<!ENTITY' in raw or b'\x00' in raw:
            raise ValueError('Неверный XML')
        ns='{http://www.w3.org/2005/sparql-results#}'
        header=False
        try:
            for _,node in ET.iterparse(io.BytesIO(raw)):
                if node.tag==ns+'head':
                    header={v.get('name') for v in node.findall(ns+'variable')}=={'kp','imdb'}
                if node.tag==ns+'result':
                    if not header:
                        raise ValueError('Неверный XML')
                    row={v.get('name'):v.findtext(ns+'literal') for v in node.findall(ns+'binding')}
                    yield row.get('kp'),row.get('imdb')
                    node.clear()
        except ET.ParseError:
            raise ValueError('Неверный XML') from None
        if not header:
            raise ValueError('Неверный XML')
        return
    if prefix.startswith(b'<'):
        raise ValueError('Страница HTML')
    columns=raw[:200].split(b'\n',1)[0]
    rows=csv.reader(io.StringIO(raw.decode('utf-8-sig')),delimiter='\t' if b'\t' in columns else ',',strict=True)
    header=[s.strip().lstrip('?') for s in next(rows,[])]
    if sorted(header)!=['imdb','kp']:
        raise ValueError('Неверные столбцы')
    for pair in rows:
        if len(pair)==2:
            yield (pair[0],pair[1]) if header[0]=='kp' else (pair[1],pair[0])


def decode_ids(raw):
    # Открытый общий справочник Wikidata CC0. При неоднозначности не выбираем первый ID.
    lookup={}
    for kp,mid in catalog_rows(raw):
        if (not isinstance(kp,str) or not isinstance(mid,str) or
                not re.fullmatch('[1-9][0-9]{0,9}',kp) or not TITLE_ID.fullmatch(mid)):
            continue
        mid=canonical_id(mid)
        if lookup.setdefault(kp,mid)!=mid:
            lookup[kp]=None
    return {k:v for k,v in lookup.items() if v}


CATALOG_BYTES=64000000
BUNDLED_IDS=Path(__file__).with_name('wikidata-film-ids.csv')
CATALOG_MIN=1000


def read_catalog_response(response):
    raw=response.read(CATALOG_BYTES+1)
    if len(raw)>CATALOG_BYTES:
        raise ValueError('Слишком большой файл')
    if raw.startswith(b'\x1f\x8b'):
        with gzip.GzipFile(fileobj=io.BytesIO(raw)) as zipped:
            raw=zipped.read(CATALOG_BYTES+1)
        if len(raw)>CATALOG_BYTES:
            raise ValueError('Слишком большой файл')
    return raw


def catalog_error(exc):
    # Не печатаем произвольные сообщения сервера, URL и данные прокси.
    if isinstance(exc,HTTPError):
        return f'HTTP {exc.code}'
    reason=exc.reason if isinstance(exc,URLError) else exc
    if isinstance(reason,TimeoutError):
        return 'истекло время ожидания'
    if isinstance(reason,ConnectionRefusedError):
        return 'соединение отклонено'
    if isinstance(exc,IncompleteHTTPRead):
        return 'соединение прервалось до конца ответа'
    if isinstance(exc,(EOFError,zlib.error,gzip.BadGzipFile)):
        return 'повреждён ответ gzip'
    if isinstance(exc,json.JSONDecodeError):
        return 'неполный или повреждённый JSON'
    if isinstance(exc,(UnicodeError,csv.Error)):
        return 'не удалось прочитать CSV'
    if isinstance(exc,ValueError):
        return {'Неверные столбцы':'ответ без ожидаемых столбцов CSV',
                'Неверный XML':'неверная структура SPARQL XML',
                'Неверный JSON':'неверная структура SPARQL JSON',
                'Страница HTML':'вместо справочника получена HTML-страница',
                'Слишком большой файл':f'ответ больше {CATALOG_BYTES//1000000} МБ',
                'Неполный ответ':'слишком мало связей, отклоняю неполную выгрузку'}.get(str(exc),'не удалось разобрать ответ')
    return type(reason).__name__


BUNDLE_DATE='2026-12-29'
BUNDLE_COUNT=257054
BUNDLE_HASH='9bab7b88fa8eb9914ffc2801f1c1b2a634e7b4c1de8b46d695571d07dae7dbea'


def local_catalog(home,log):
    """Выбираем новую рабочую копию. Дата архива не зависит от момента распаковки."""
    path=home/'wikidata-film-ids.csv'
    choices=[]
    if BUNDLED_IDS and BUNDLED_IDS.is_file():
        choices.append((datetime.fromisoformat(BUNDLE_DATE).timestamp(),BUNDLED_IDS,True))
    try:
        if path.is_file():
            choices.append((path.stat().st_mtime,path,False))
    except OSError:
        pass
    for stamp,file,bundle in sorted(choices,key=lambda row:row[0],reverse=True):
        try:
            if file.stat().st_size>CATALOG_BYTES:
                raise ValueError
            raw=file.read_bytes()
            if bundle and hashlib.sha256(raw).hexdigest()!=BUNDLE_HASH:
                raise ValueError
            data=decode_ids(raw)
            if len(data)<CATALOG_MIN or (bundle and len(data)!=BUNDLE_COUNT):
                raise ValueError
        except (ValueError,csv.Error,OSError):
            log('Справочник · повреждённая или неполная копия пропущена.')
            continue
        label='из архива' if bundle else 'из профиля'
        log(f'Справочник {label} · {len(data)} связей · {datetime.fromtimestamp(stamp):%d.%m.%Y}.')
        return data,stamp
    return {},0


def save_catalog(path,found):
    # Сохраняем лишь валидные пары, а не тело HTTP-ответа.
    tmp=path.with_suffix('.csv.tmp')
    try:
        with tmp.open('w',encoding='ascii',newline='') as f:
            f.write('kp,imdb\n')
            for key in sorted(found,key=int):
                f.write(f'{key},{found[key]}\n')
        tmp.replace(path)
    finally:
        if tmp.exists():
            tmp.unlink()


def retry_delay(value,now):
    try:
        if value and value.strip().isdigit():
            return max(1,int(value))
        if value:
            return max(1,int(parsedate_to_datetime(value).timestamp()-now)+1)
    except (ValueError,TypeError,OverflowError,OSError):
        pass
    return 1800


def public_ids(home,log,*,fast=False,force=False):
    # Один и тот же запрос для всех пользователей. Профиль и состав списка не передаются.
    path=home/'wikidata-film-ids.csv'
    retry=home/'wikidata-retry-v3.txt'
    cached,stamp=local_catalog(home,log)
    if not force and cached and time.time()-stamp<30*86400:
        return cached
    if not force and fast and retry.is_file() and 0<=time.time()-retry.stat().st_mtime<1800:
        log('Недавнее обновление не удалось. До следующей попытки использую сохранённые данные.')
        return cached
    log('Загружаю общий справочник Wikidata. Личный список в запрос не входит.')
    query=('PREFIX wdt: <http://www.wikidata.org/prop/direct/> '
           'SELECT ?kp ?imdb WHERE { ?film wdt:P2603 ?kp ; wdt:P345 ?imdb . }')
    headers={'Accept':'application/sparql-results+json',
             'User-Agent':'KinopoiskIMDbLocal/6.2.3 (https://github.com/AzdarChankurov/Kinopoisk-to-IMDb)'}
    sources=[
        Request('https://query.wikidata.org/sparql?'+urlencode({'query':query,'format':'json'}),headers=headers),
        Request('https://qlever.dev/api/wikidata',data=query.encode('ascii'),
                headers={**headers,'Content-Type':'application/sparql-query'})]
    for req in sources:
        # urllib при выборе прокси заменяет req.host адресом посредника.
        host=req.host
        pause=home/('catalog-'+host+'.retry')
        try:
            until=int(pause.read_text(encoding='ascii'))
        except (OSError,ValueError):
            until=0
        if until>time.time():
            log(f'Справочник · {host} · пауза после HTTP 429, ещё {int(until-time.time())+1} с.')
            continue
        try:
            with urlopen(req,timeout=30 if fast else 65) as f:
                raw=read_catalog_response(f)
            found=decode_ids(raw)
            if len(found)<max(CATALOG_MIN,len(cached)*9//10):
                raise ValueError('Неполный ответ')
        except (OSError,ValueError,csv.Error,HTTPException,EOFError,zlib.error) as exc:
            route=' через прокси' if req.host!=host else ''
            reason=catalog_error(exc)
            if isinstance(exc,HTTPError):
                if exc.code==429:
                    now=time.time()
                    delay=retry_delay((exc.headers or {}).get('Retry-After'),now)
                    reason+=f', повтор не раньше чем через {delay} с'
                    try:
                        pause.write_text(str(int(now)+delay+1),encoding='ascii')
                    except OSError:
                        log('Не удалось сохранить время следующего запроса.')
                exc.close()
            log(f'Справочник · {host}{route} · {reason}.')
            continue
        route=' через прокси' if req.host!=host else ''
        log(f'Справочник · {host}{route} · получено связей {len(found)}.')
        try:
            save_catalog(path,found)
        except OSError:
            if force:
                raise Halt('Таблица получена, но не удалось сохранить справочник. Закрой CSV и повтори команду.') from None
            log('Справочник доступен только на этот запуск. Не удалось сохранить копию.')
        else:
            log('Справочник обновлён и сохранён в профиле.')
        return found
    if fast or force:
        try:
            retry.touch()
        except OSError:
            pass
    message=('Обновить справочник не удалось. '+(f'Сохранено связей · {len(cached)}.' if cached else
              'Рабочей копии нет. Распакуй архив целиком или выполни update-catalog позже.'))
    if force:
        raise Halt(message)
    log(message+' Для запуска без справочника добавь --no-catalog.')
    return cached


def catalog_summary(home):
    data,_=local_catalog(home,print)
    if not data:
        raise Halt('Нет рабочей копии. Распакуй архив целиком или выполни update-catalog.')
    if (home/'library.json').is_file():
        lib=Library.load(home)
        for name,rows in [('Оценки',lib.items(Command('import-ratings'))),
                          ('Просмотрено',lib.items(Command('import-watched'))),('Буду смотреть',lib.planned)]:
            if rows:
                print(f'{name} · известен ID IMDb для {sum(x.kp in data for x in rows)} из {len(rows)}.')
        print('Это наличие связи в справочнике. Команда не проверяет статус переноса на сайте.')
    return 0


def catalog_conflicts(home,items,links,overrides,log):
    """Локальный запрет на снятие при расхождении ID. Никогда не загружаем справочник здесь."""
    data,_=local_catalog(home,lambda _:None)
    blocked=set()
    for x in items:
        kp=x.kp
        if kp not in links or kp not in data:
            continue
        old=canonical_id(links[kp])
        if data[kp]!=old and overrides.get(kp)!=old:
            blocked.add(kp)
            log(f'Пропуск · {x.title} ({x.year}), КП {kp} · в отчёте {old}, '
                f'в справочнике {data[kp]}. Проверь пару ID вручную.')
    return blocked


def title_key(s):
    return norm(re.sub(r'\s*[‐‑–—]\s*','-',s))


def title_keys(titles):
    return {key for t in titles if t and (key:=title_key(t))}


def series_meta(text):
    return bool(SERIES_RE.search(text) or re.match(r'^\d{4}\s*(?:[–—]|-(?=\s*\d{4}\b))',text))


def romanized_title(title):
    """Дополнительный запрос для названий вроде «Чайник» → Chaynik."""
    if len(re.findall('[а-яё]',title,re.I))<4 or re.search('[a-z]',title,re.I):
        return ''
    table=dict(zip('абвгдеёжзийклмнопрстуфхцчшщъыьэюя',
                   ('a','b','v','g','d','e','yo','zh','z','i','y','k','l','m','n','o','p','r','s',
                    't','u','f','kh','ts','ch','sh','shch','','y','','e','yu','ya')))
    return ''.join(table.get(c,c) for c in title.lower()).capitalize()


def search_facts(meta):
    """Год может идти после хронометража или локализованного типа."""
    meta=clean(meta)
    if NOT_MOVIE.search(meta):
        return None
    date=re.search(r'(?:^|[\s·•(|,])((?:18|19|20)\d{2})(?!\d)',meta)
    if not date:
        return '',None
    if re.search(r'\b(?:born|died|родился|умер)\b',meta[:date.start(1)],re.I):
        return None
    show=bool(SERIES_RE.search(meta) or series_meta(meta[date.start(1):]))
    return date[1],show


@dataclass(frozen=True)
class CardCandidates:
    """Список для чтения в основной вкладке. Разрешения на запись пока нет."""
    ids: tuple
    names: tuple


def search_matches(rows,x,titles,*,near=True):
    # Соседний год допустим для поиска кандидатов. До записи проверяем карточку.
    wanted=title_keys(titles)
    out={}
    localized=set()
    adjacent=set()
    for href,caption,meta in rows:
        mid=TITLE_PATH.fullmatch(imdb_path(href))
        facts=search_facts(meta)
        if (not mid or not facts or not facts[0] or not YEAR_RE.fullmatch(x.year)
                or abs(int(facts[0])-int(x.year))>int(near)
                or facts[1]!=(x.kind==SHOW)):
            continue
        ident=canonical_id(mid[1])
        if title_key(caption) in wanted:
            out[ident]=caption
        else:
            (localized if facts[0]==x.year else adjacent).add(ident)
    return out or {mid:'' for mid in sorted(localized or adjacent)}


def verify_identity(ns,x,names,direct,*,near=False):
    h=next((i for i,n in enumerate(ns) if role(n)=='heading' and prop(n,'level')==1),None)
    if h is None:
        raise NotReady
    title=name(ns[h])
    root=next((name(n) for n in ns if role(n)=='RootWebArea'),'')
    header=[]
    for n in ns[h+1:h+30]:
        if name(n).lower() in ('imdb rating','рейтинг imdb','your rating') or role(n)=='button':
            break
        if role(n) in ('StaticText','link'):
            header.append(name(n))
    originals=[]
    for i,s in enumerate(header):
        prefix=re.match(r'^(?:original title|оригинальное название)\s*:\s*',s,re.I)
        if prefix:
            original=s[prefix.end():]
            if not original and i+1<len(header) and not YEAR_RE.match(header[i+1]):
                original=header[i+1]
            if original:
                originals.append(original)
    meta=re.search(r'\(([^()]*(?:18|19|20)\d{2}[^()]*)\)\s*[-–—]\s*IMDb\s*$',root,re.I)
    description=meta[1] if meta else ' '.join(s for s in header if s not in originals and ':' not in s)
    year=YEAR_RE.search(description)
    if not year:
        raise NotReady
    if NOT_MOVIE.search(description) or series_meta(description)!=(x.kind==SHOW):
        raise MatchMiss('Тип на IMDb не совпал с Кинопоиском · '+description[:65])
    same=bool(title_keys([title,*originals]) & title_keys(names))
    if not x.year or abs(int(year[0])-int(x.year))>int(near or direct):
        raise MatchMiss('Проверь год выпуска · IMDb '+year[0])
    # Для локализованного названия допускается однозначная связь по ID,
    # но только при точном совпадении года и типа.
    if not same and not (direct and year[0]==x.year):
        raise DifferentName(title)
    return title


def watch_action(n):
    label=name(n).casefold()
    if re.match(r'^(?:remove from (?:your )?watchlist|(?:in|on|added to) (?:your )?watchlist|watchlisted|в списке просмотра|удалить из списка просмотра)(?:\s|$)',label):
        return 'in'
    if re.fullmatch(r'(?:add to (?:your )?watchlist|добавить в список просмотра)(?:\s+added by [\d.,+ km]+ users?)?',label):
        if any(prop(n,k) in (True,'true') for k in ('pressed','checked','selected')):
            return 'in'
        if enabled(n):
            return 'add'
    return None


def hero_buttons(b):
    doc=b.cmd('DOM.getDocument',depth=0)['root']['nodeId']
    selector=('[data-testid="hero-media__poster"] [role="button"][data-testid^="poster-watchlist-ribbon-"],'
              'button[data-testid="tm-box-wl-button"]')
    hits=b.cmd('DOM.querySelectorAll',nodeId=doc,selector=selector)['nodeIds']
    return {b.cmd('DOM.describeNode',nodeId=i,depth=0)['node']['backendNodeId'] for i in hits}


def primary_action(ns,ids):
    choices=[(watch_action(n),n) for n in ns if role(n)=='button' and n.get('backendDOMNodeId') in ids]
    states={status for status,n in choices if status}
    if len(states)!=1:
        raise NotReady
    return max(((status,n) for status,n in choices if status),key=lambda pair:len(name(pair[1])))


def watched_action(ns,title):
    """IMDb именует обе кнопки по заголовку фильма. На странице есть и чужие карточки."""
    start=next((i for i,n in enumerate(ns) if role(n)=='heading' and prop(n,'level')==1
                and name(n)==title),None)
    if start is None:
        raise NotReady
    labels={'watched '+title.casefold():'in','mark '+title.casefold()+' as watched':'add'}
    matches=[]
    for n in ns[start+1:]:
        if role(n)=='heading' and prop(n,'level') in (1,2):
            break
        state=labels.get(name(n).casefold())
        if state and role(n)=='button':
            matches.append((state,n))
    if len(matches)!=1:
        raise NotReady
    state,button=matches[0]
    if state=='add':
        if not enabled(button) or any(prop(button,k) not in (None,False,'false')
                                      for k in ('pressed','checked','selected')):
            raise NotReady
        # При загрузке IMDb может показать пустую кнопку до получения личной оценки.
        if personal_rating(ns,start).rating is not None:
            raise NotReady
    return state,button


HISTORY_LINKS=r"""(() => Array.from(
    document.querySelectorAll('a[href*="/title/tt"]'),a=>a.href
))()"""


def history_ids(links):
    # Только ссылки самой истории, без рекомендаций и полосы Recently viewed.
    found=set()
    for link in links:
        m=TITLE_PATH.fullmatch(imdb_path(link))
        if m and re.fullmatch(r'wh_[it]_\d+',parse_qs(urlsplit(link).query).get('ref_',[''])[0]):
            found.add(canonical_id(m[1]))
    return found


IMDB_OWNER=re.compile(r'(?:ur[0-9]{1,20}|p\.[A-Za-z0-9_-]{3,100})')
ACCOUNT_VIEW=r"""(() => {
    const btn=document.querySelector('[aria-label="Toggle account menu"],[aria-label="Меню аккаунта"]');
    const root=btn?.closest('header,nav')||document.querySelector('header')||document.querySelector('nav');
    return {name:btn?.innerText.trim()||btn?.querySelector('img')?.alt||'',
      links:Array.from(root?.querySelectorAll('a[href*="/user/"]')||[],a=>a.href)};
})()"""


def imdb_owner(url,section):
    parts=imdb_path(url).strip('/').split('/')
    if len(parts)==3 and parts[0]=='user' and parts[2]==section and IMDB_OWNER.fullmatch(parts[1]):
        return parts[1]
    return None


def privacy(ns):
    labels={name(n).casefold() for n in ns if role(n) in ('button','StaticText','image','status','switch')}
    if labels & PUBLIC or any(re.fullmatch(r'(?:list )?(?:privacy|visibility):?\s*(?:semi-)?public',s) for s in labels):
        return 'public'
    if labels & PRIVATE or any(re.fullmatch(r'(?:list )?(?:privacy|visibility):?\s*private',s) for s in labels):
        return 'private'
    return 'unknown'


def check_section(ns,mode):
    guard(ns)
    if not signed_in(ns):
        raise NotReady
    labels={name(n).casefold() for n in ns if role(n)=='heading' and prop(n,'level')==1}
    if mode=='watchlist':
        valid=any('watchlist' in s or 'список просмотра' in s or 'список для просмотра' in s for s in labels)
    elif mode=='watched':
        valid=bool(labels & {'your watch history','ваша история просмотров','история просмотров'})
    else:
        valid=any(re.match(r'^(your ratings(?: history)?|ваши оценки|история ваших оценок)(?:\s*[-|].*)?$',
                 name(n),re.I) for n in ns if role(n) in ('heading','RootWebArea'))
    if not valid:
        raise NotReady


class ImportSite(Site):
    def __init__(self,browser,mode,*,audit=False,sleep=time.sleep,ask=input):
        super().__init__(browser,sleep=sleep)
        self.mode=mode
        self.audit=audit
        self.ask=ask
        self.owner=None
        self.label=''
        self.manual_private=False
        self.sent=False
        self.mid=''
        self.preview={}
        self.strict=False
        self.linked=False
        self.library=None
        self.choice_home=None
        self.kp_link=''
        self.search_rows={}
        self.fast=False
        self.lookup_only=False
        self.pipeline=None

    @property
    def destination(self):
        return f'{SITE}/user/{self.owner}/{DEST_PATH[self.mode]}/'

    def check_identity(self,before_write=False,*,require_id=False):
        if not self.owner:
            raise Halt('Сначала подтверди профиль IMDb.')
        if not imdb_path(self.b.url()):
            raise Halt('Не подтверждён адрес IMDb.')
        info=read_view(self.b,ACCOUNT_VIEW)
        label=clean(info['name'])
        ids={imdb_owner(url,'watchlist') for url in info['links']}-{None}
        if (ids and ids!={self.owner}) or (self.label and label!=self.label):
            raise Halt('Изменился профиль IMDb. Остановлено без дальнейшей записи.')
        if not self.label and label:
            self.label=label
        if not ids and (require_id or (before_write and not label)):
            self.verify_in_background()

    def verify_in_background(self):
        # У компактной шапки иногда нет подписи аккаунта. Проверяем, в чей
        # Watchlist направляет IMDb, сохраняя открытую рабочую карточку.
        browser=self.b
        old_session,old_target=browser.session,browser.target
        target=browser.call('Target.createTarget',{'url':MY_WL,'background':True})['targetId']
        try:
            browser.attach(target)
            for _ in range(35):
                current=imdb_owner(browser.url(),'watchlist')
                if current and current!=self.owner:
                    raise Halt('Изменился профиль IMDb. Операция отменена.')
                if current==self.owner:
                    try:
                        check_section(list(lines(browser.tree())),'watchlist')
                        return
                    except NotReady:
                        pass
                self.sleep(.4)
            raise Halt('Не удалось повторно подтвердить аккаунт IMDb.')
        finally:
            browser.session,browser.target=old_session,old_target
            browser.call('Target.closeTarget',{'targetId':target})

    def verify(self):
        self.verify_account()
        if self.mode!='watchlist':
            return self.open_section()
        return self.verify_section()

    def verify_account(self):
        # Короткий адрес перенаправляет к Watchlist текущего пользователя.
        # Никогда не берём ID из произвольной открытой карточки чужого профиля.
        self.stage='проверка аккаунта IMDb'
        self.b.go(MY_WL)
        for i in range(40):
            uid=imdb_owner(self.b.url(),'watchlist')
            if uid:
                if self.owner and self.owner!=uid:
                    raise Halt('В IMDb сменился аккаунт. Выйди из команды и начни заново.')
                ns=list(lines(self.b.tree()))
                try:
                    check_section(ns,'watchlist')
                    if imdb_owner(self.b.url(),'watchlist')==uid:
                        self.owner=uid
                        break
                except NotReady:
                    pass
            elif i>4 and re.search(r'/registration/|/signin|/ap/signin',self.b.url()):
                raise Halt('Закончи вход в IMDb в отдельном Chrome.')
            self.sleep(.45)
        else:
            raise Halt('Не определён текущий профиль. Войди в IMDb, выбери язык English и открой Watchlist.')
        return self.owner

    def open_section(self):
        if self.mode!='watched':
            self.b.go(self.destination)
            return self.verify_section()
        # История может отставать от карточки. Каждая сверка загружает страницу заново.
        self.b.cmd('Network.setCacheDisabled',cacheDisabled=True)
        try:
            self.b.go(self.destination)
            return self.verify_section()
        finally:
            if not self.b.closed:
                self.b.cmd('Network.setCacheDisabled',cacheDisabled=False)

    def verify_section(self):
        self.stage='проверка '+DEST_NAME[self.mode]
        section=DEST_PATH[self.mode]
        for i in range(40):
            current=imdb_owner(self.b.url(),section)
            if current and current!=self.owner:
                raise Halt('Изменился профиль IMDb. Операция отменена.')
            if current==self.owner:
                # Для истории всё равно ждём загрузки приватности. Пока
                # страница формируется, не передаём всё дерево из Chrome.
                if self.fast and self.mode=='watched' and not self.audit and i<4:
                    self.sleep(.45)
                    continue
                ns=list(lines(self.b.tree()))
                self.last=ns
                try:
                    check_section(ns,self.mode)
                    self.check_identity()
                    state=privacy(ns)
                    if not self.audit:
                        if self.mode=='watched' and i<4:
                            raise NotReady
                        if state=='public':
                            raise Halt('Список открыт. Выбери Private в '+DEST_NAME[self.mode]+' и сохрани.')
                        if self.mode=='watched' and state!='private':
                            raise NotReady
                        if state=='unknown' and not self.manual_private:
                            if i<7:
                                raise NotReady
                            print('IMDb не показал видимость. Проверь настройки '+DEST_NAME[self.mode]+'.')
                            if self.ask('Если стоит Private, закрой настройки и введи private. Иначе введи back. ').strip().lower()!='private':
                                raise Cancelled
                            self.manual_private=True
                            continue
                    if imdb_owner(self.b.url(),section)==self.owner:
                        if self.mode=='watched' and self.audit and state=='public':
                            print('Your watch history открыта (Public). Для импорта потребуется Private.')
                        return self.owner
                except NotReady:
                    pass
            self.sleep(.45)
        raise Halt('Проверь вход, раздел '+DEST_NAME[self.mode]+' и язык English.'+
                   (' Для переноса просмотров нужен видимый статус Private.'
                    if self.mode=='watched' and not self.audit else ''))

    def read_card(self,url,step,parse,timeout):
        """Повторяем только загрузку карточки до любых действий с ней."""
        for attempt in range(2):
            try:
                return self.wait(url,step,parse,timeout)
            except WaitTimeout:
                if self.sent:
                    raise
                check_page(self.b.url(),url)
                guard(self.last)
                if signed_in(self.last):
                    self.check_identity()
                if attempt:
                    if not signed_in(self.last):
                        # Отличаем пустую карточку от потери входа или блокировки.
                        self.verify()
                    raise IncompleteRead('Тайм-аут после двух попыток · '+step) from None
                print('    Карточка IMDb не загрузилась. Повторяю чтение один раз.',flush=True)
                self.sleep(1)
                self.open_page(url)

    def process_score(self,x,names,direct,audit):
        if type(x.score)!=int or not 1<=x.score<=10:
            raise Review('Нет допустимой оценки Кинопоиска.')
        url=f'{SITE}/title/{self.mid}/'
        def find(ns):
            if not signed_in(ns):
                raise NotReady
            title=verify_identity(ns,x,names,direct,near=not self.strict or self.linked)
            movie=Movie(self.mid,x.score,title)
            return movie,card(ns,movie).rating
        m,actual=self.read_card(url,'сверка названия и личной оценки',find,22)
        note=m.title
        if actual is None:
            if audit:
                return 'можно добавить',self.mid,note
            if requested_stop():
                raise KeyboardInterrupt
            sent,actual=self.write(m)
            if sent:
                return 'добавлено',self.mid,note
        if actual!=x.score:
            return 'расхождение',self.mid,f'В IMDb осталось {actual}/10 · '+note
        return 'совпадает',self.mid,note

    def original(self,x):
        self.stage='оригинальное название на Кинопоиске'
        self.kp_link=''
        self.b.go(x.url)
        for _ in range(15):
            if self.b.url().split('?')[0].rstrip('/')==x.url.rstrip('/'):
                heading,other,*extra=read_view(self.b,KP_ORIGINAL)
                if heading:
                    if not title_key(heading).startswith(title_key(x.title)):
                        return ''
                    if extra and title_key(re.sub(r'\s*\([^()]*\)\s*$','',heading))==title_key(x.title):
                        links={canonical_id(m[1]) for url in extra[0] if (m:=TITLE_PATH.fullmatch(imdb_path(url)))}
                        if len(links)==1 and kp_title_url(self.b.url(),x):
                            self.kp_link=next(iter(links))
                    text=clean(other.splitlines()[0]) if other else ''
                    text=re.sub(r'\s*\d{1,2}\+\s*$','',text)
                    return text if len(text)<180 and title_key(text) else ''
            elif 'captcha' in self.b.url():
                raise Halt('Кинопоиск запросил проверку при поиске названия.')
            self.sleep(.45)
        return ''

    def search(self,x,q,names):
        self.stage='поиск на IMDb'
        self.b.go(SITE+'/find/?'+urlencode({'q':q,'s':'tt'}))
        previous=None
        for i in range(24):
            page=self.b.url()
            if imdb_path(page).rstrip('/')=='/find' and parse_qs(urlsplit(page).query).get('q',[''])[0].casefold()==q.casefold():
                view=read_view(self.b,SEARCH_VIEW)
                if view['rows'] or view['empty']:
                    if previous==view and self.b.url()==page:
                        for href,caption,meta in view['rows']:
                            m=TITLE_PATH.fullmatch(imdb_path(href))
                            if m:
                                self.search_rows.setdefault(canonical_id(m[1]),(caption,meta))
                        return search_matches(view['rows'],x,names,near=not self.strict)
                    previous=view
                    self.sleep(.15 if self.fast else .3)
                    continue
            if i in (4,15):
                guard(list(lines(self.b.tree())))
            self.sleep(.45)
        raise IncompleteRead('Поиск IMDb не дал читаемых результатов')

    def resolve(self,x,index):
        names=[x.title]
        self.search_rows={}
        self.kp_link=''
        if not x.year:
            raise MatchMiss('На Кинопоиске не указан год')
        if x.kp in index:
            mid,alias=index[x.kp]
            if not mid:
                raise MatchMiss('Справочники указывают разные ID IMDb. Сверь карточки и используй match.')
            # У файла с названиями есть дополнительное условие: одно из них
            # обязательно должно быть подтверждено на карточке.
            return mid,names+[alias],not bool(alias)
        if x.kp in self.preview:
            # Результат поиска экономит запросы. Карточку и отметку читаем заново.
            _,mid,title=self.preview[x.kp]
            return mid,names+[title],False
        other=self.original(x)
        if other and title_key(other)!=title_key(x.title):
            names.append(other)
        if self.kp_link and not self.strict:
            return self.kp_link,names,True
        queries=list(reversed(names))
        latin=romanized_title(x.title)
        if latin and not self.strict and title_key(latin) not in title_keys(names):
            names.append(latin)
            if not other or title_key(x.title)==title_key(other):
                queries.append(latin)
        localized=set()
        for query in queries:
            self.sleep(.12 if self.fast else .55)
            try:
                found=self.search(x,query,names)
            except IncompleteRead:
                if self.mode!='watched' or self.sent or self.lookup_only:
                    raise
                ns=list(lines(self.b.tree()))
                guard(ns)
                if not signed_in(ns) or imdb_path(self.b.url()).rstrip('/')!='/find':
                    self.verify()
                else:
                    self.check_identity()
                print('    Поиск IMDb не загрузился. Повторю чтение один раз.',flush=True)
                self.sleep(2)
                if requested_stop():
                    raise KeyboardInterrupt
                found=self.search(x,query,names)
            if any(found.values()):
                if len(found)>1:
                    raise MatchMiss('Несколько совпадений по названию, типу и году')
                mid=next(iter(found))
                # Второй одноимённый результат может быть ремейком с нечитаемой датой.
                other_ids=[k for k,(label,meta) in self.search_rows.items()
                           if k!=mid and title_key(label) in title_keys(names) and search_facts(meta)==('',None)]
                if other_ids:
                    return CardCandidates((mid,*other_ids),tuple(names))
                return mid,names,False
            localized.update(found)
        # Выдача нужна для подбора ID. Без даты или при неполном типе
        # сверяем краткий список по заголовкам самих карточек.
        candidates=[]
        strong=[]
        for mid,(label,meta) in self.search_rows.items():
            facts=search_facts(meta)
            if facts is None:
                continue
            year,show=facts
            if title_key(label) in title_keys(names) and not year:
                strong.append(mid)
            if year and abs(int(year)-int(x.year))>int(not self.strict):
                continue
            if show and x.kind!=SHOW:
                continue
            if not year or mid in localized or x.kind==SHOW or title_key(label) in title_keys(names):
                candidates.append(mid)
        candidates=list(dict.fromkeys([*candidates,*sorted(localized)]))
        if len(candidates)>4 and strong:
            candidates=strong
        if len(candidates)==1:
            return candidates[0],names,False
        if candidates:
            return CardCandidates(tuple(candidates),tuple(names))
        if not self.search_rows:
            raise MatchMiss('IMDb не показал карточек · поиск по '+ ' / '.join(queries))
        raise MatchMiss(f'Найдено карточек IMDb · {len(self.search_rows)}. В выдаче другой год или тип · '
                        f'{x.kind}, {x.year} · поиск по '+ ' / '.join(queries))

    def probe_cards(self,x,pool):
        """Читаем только заголовки и альтернативные названия. Ни одной кнопки записи."""
        if self.lookup_only or self.sent:
            raise Halt('Нельзя открывать дополнительные карточки на этом этапе.')
        if len(pool.ids)>4:
            raise MatchMiss(f'Подходят несколько карточек · {len(pool.ids)}. Нужен выбор фильма.')
        names=list(pool.names)
        hits=[]
        for mid in pool.ids:
            if requested_stop():
                raise KeyboardInterrupt
            url=SITE+'/title/'+mid+'/'
            def identify(ns):
                if not signed_in(ns):
                    raise NotReady
                return verify_identity(ns,x,names,False,near=not self.strict)
            try:
                self.open_page(url)
                title=self.wait(url,'сверка кандидата IMDb',identify,10)
            except DifferentName as exc:
                check_page(self.b.url(),url)
                if self.strict or not self.matches_aka(mid,names):
                    continue
                title=exc.title
            except MatchMiss:
                continue
            except (DifferentTitle,WaitTimeout):
                raise IncompleteRead('Не удалось проверить все подходящие карточки IMDb.') from None
            hits.append((mid,title))
        if len(hits)!=1:
            raise MatchMiss(f'Проверено карточек IMDb · {len(pool.ids)}. Совпало · {len(hits)}. Нужен выбор фильма.')
        mid,title=hits[0]
        return mid,names+[title],False

    def select_title(self,x,reason):
        """Пользователь выбирает только карточку. Оценивание остаётся в обычном цикле."""
        if self.sent or self.strict or self.lookup_only or self.choice_home is None:
            raise reason
        print(f'    {reason}\n    Кинопоиск · {x.title} ({x.year}) · {x.kind} · {x.url}')
        self.stage='ручной выбор карточки IMDb'
        self.b.go(SITE+'/find/?'+urlencode({'q':x.title,'s':'tt'}))
        while True:
            answer=self.ask('Открой фильм по обложке в этой вкладке и введи ready, либо вставь ссылку или ttID. '
                            'Enter — пропуск, back — выход → ').strip()
            if answer.lower() in ('q','й','back','exit'):
                raise Cancelled
            if not answer or answer.lower()=='skip':
                raise reason
            candidate=self.b.url() if answer.lower()=='ready' else answer
            match=TITLE_PATH.fullmatch(imdb_path(candidate))
            mid=canonical_id(match[1]) if match else candidate.lower()
            if not TITLE_ID.fullmatch(mid):
                print('Нужна открытая карточка IMDb. Не нажимай Rate или Watched.')
                continue
            url=SITE+'/title/'+mid+'/'
            def identify(ns):
                if not signed_in(ns):
                    raise NotReady
                headings=[name(n) for n in ns if role(n)=='heading' and prop(n,'level')==1]
                if len(headings)!=1 or not title_key(headings[0]):
                    raise NotReady
                return verify_identity(ns,x,headings,False,near=True)
            try:
                self.open_page(url)
                title=self.wait(url,'проверка выбранной карточки',identify,12)
            except (MatchMiss,DifferentTitle,WaitTimeout) as exc:
                print('Выбор отклонён · '+str(exc))
                continue
            self.check_identity(require_id=True)
            print(f'Кинопоиск · {x.title} ({x.year}) · {x.kind}\nIMDb · {title} · {url}')
            if prompt('Сохранить эту пару и продолжить? yes — да, Enter — пропуск → ',
                      ('yes',''),self.ask)!='yes':
                raise reason
            check_page(self.b.url(),url)
            self.check_identity(require_id=True)
            set_match(self.choice_home,x.kp,mid,selected=(x,title))
            return mid,title

    def matches_aka(self,mid,names):
        """При переводе сверяем названия в разделе Also known as того же ID."""
        self.stage='проверка альтернативных названий IMDb'
        path=f'/title/{mid}/releaseinfo'
        self.b.go(SITE+path+'/')
        wanted=title_keys(names)
        for i in range(12):
            page=self.b.url()
            if imdb_path(page).rstrip('/')==path:
                labels=read_view(self.b,AKA_VIEW)
                if labels:
                    if self.b.url()!=page:
                        raise Halt('Страница изменилась во время проверки названий.')
                    return bool(title_keys(labels)&wanted)
            if i in (3,10):
                guard(list(lines(self.b.tree())))
            self.sleep(.35)
        return False

    def inspect(self,x,names,direct,*,confirm=False):
        url=SITE+'/title/'+self.mid+'/'
        section=DEST_NAME[self.mode]
        def find(ns):
            if not signed_in(ns):
                raise NotReady
            title=verify_identity(ns,x,names,direct,near=not self.strict or self.linked)
            if self.mode=='watched':
                state,button=watched_action(ns,title)
                if state=='in':
                    self.check_identity()
            else:
                state,button=primary_action(ns,hero_buttons(self.b))
            if confirm and state!='in':
                raise NotReady
            return state,button,title
        if not confirm:
            return self.read_card(url,'проверка карточки и '+section,find,13)
        try:
            return self.wait(url,'подтверждение '+section,find,10)
        except WaitTimeout:
            raise Halt('IMDb не подтвердил добавление. Повторно кнопку не нажимаю.') from None

    def read_history(self,*,just_verified=False):
        """Возвращает только реально видимые ID. Отсутствие ID не означает, что нужен ещё один клик."""
        if self.mode!='watched' or self.audit or not self.owner:
            raise Halt('Для подтверждения просмотров нужен профиль импорта.')
        if not just_verified or imdb_owner(self.b.url(),'watchhistory')!=self.owner:
            self.open_section()
        self.stage=HISTORY_STAGE
        ns=list(lines(self.b.tree()))
        self.last=ns
        try:
            check_section(ns,'watched')
        except NotReady:
            raise Halt('Не подтверждён вход в историю IMDb.') from None
        if privacy(ns)!='private':
            raise Halt('Не подтверждён режим Private в Your watch history.')
        self.check_identity()
        ids=history_ids(read_view(self.b,HISTORY_LINKS))
        if imdb_owner(self.b.url(),'watchhistory')!=self.owner:
            raise Halt('При сверке истории изменился профиль IMDb.')
        return ids

    def diagnostics(self,folder):
        labels=['Кинопоиск → IMDb','Этап — '+self.stage,'ID IMDb — '+self.mid]
        for n in self.last:
            s=name(n)
            if role(n)=='button' and (re.fullmatch(r'(?:add to |in |remove from )?watchlist|список просмотра|rate(?: [0-9]+)?|mark .+ as watched|watched .+',s,re.I) or
                                      s.casefold() in PRIVATE|PUBLIC|MENU):
                row='Кнопка · '+s[:100]
                if row not in labels:
                    labels.append(row)
        atom_text(folder/'diagnostics.txt','\n'.join(labels[:16]))

    def process(self,x,index,audit,*,strict=False):
        if self.lookup_only:
            raise Halt('Фоновая вкладка доступна только для поиска.')
        self.sent=False
        self.strict=strict
        # При очистке перевод и соседний год допустимы только для сверенной
        # пары ID с известным названием IMDb. Карточку и личный балл читаем заново.
        self.linked=bool(strict and x.kp in index and index[x.kp][1])
        self.mid=''
        self.last=[]
        self.evidence=[]
        if audit!=self.audit or (self.mode=='ratings')!=(x.score is not None):
            raise Halt('Режим обработки не совпал с содержимым источника.')
        if self.pipeline is None:
            resolved=self.resolve(x,index)
        else:
            self.stage='поиск соответствия'
            resolved=self.pipeline.resolve(x,index)
        if isinstance(resolved,CardCandidates):
            resolved=self.probe_cards(x,resolved)
        self.mid,names,direct=resolved
        if strict and direct:
            # Для очистки одного ID и совпавшего года недостаточно.
            # Допускаем локализованное или оригинальное название с обеих сторон.
            names=[x.title,self.original(x)]
            latin=romanized_title(x.title)
            if latin:
                names.append(latin)
            if self.kp_link and self.kp_link!=self.mid:
                raise MatchMiss('Ссылка на Кинопоиске указывает на другой ID IMDb.')
            direct=False
        url=SITE+'/title/'+self.mid+'/'
        self.stage='открытие фильма'
        try:
            self.open_page(url)
        except DifferentTitle as e:
            raise Review(str(e)) from None
        try:
            return self.process_card(x,names,direct,audit,url)
        except DifferentName as exc:
            if strict or self.sent:
                raise
            check_page(self.b.url(),url)
            if direct:
                other=self.original(x)
                if other:
                    names.append(other)
            if title_key(exc.title) not in title_keys(names):
                if not self.matches_aka(self.mid,names):
                    raise
                names.append(exc.title)
            # Ещё раз читаем саму карточку. Перевод не отменяет проверок
            # адреса, года, типа, входа и текущего состояния кнопки.
            self.open_page(url)
            return self.process_card(x,names,False,audit,url)

    def process_card(self,x,names,direct,audit,url):
        if x.score is not None:
            return self.process_score(x,names,direct,audit)
        watched=self.mode=='watched'
        existing=EXISTING[self.mode]
        section=DEST_NAME[self.mode]
        state,button,title=self.inspect(x,names,direct)
        if state=='in':
            return existing,self.mid,title
        if audit and not watched:
            return 'можно добавить',self.mid,title
        self.sleep(1.3)
        state,again,title=self.inspect(x,names,direct)
        if state=='in':
            return existing,self.mid,title
        if again['backendDOMNodeId']!=button['backendDOMNodeId'] or name(again)!=name(button):
            raise Review('Кнопка изменилась во время загрузки. Ничего не отправлено.')
        if audit:
            return 'можно добавить',self.mid,title
        check_page(self.b.url(),url)
        if requested_stop():
            raise KeyboardInterrupt
        self.stage='добавление в '+section
        self.check_identity(before_write=True,require_id=watched)
        check_page(self.b.url(),url)
        # Асинхронно загруженная кнопка могла смениться за время проверки входа.
        state,final,title=self.inspect(x,names,direct)
        if state=='in':
            return existing,self.mid,title
        if final['backendDOMNodeId']!=again['backendDOMNodeId'] or name(final)!=name(again):
            raise Review('Кнопка '+section+' изменилась. Отправка отменена.')
        self.stage='добавление в '+section
        def recheck():
            if requested_stop():
                raise KeyboardInterrupt
            check_page(self.b.url(),url)
            self.check_identity(before_write=True)
            ns=list(lines(self.b.tree()))
            guard(ns)
            try:
                current=verify_identity(ns,x,names,direct,near=not self.strict or self.linked)
                action,node=watched_action(ns,current)
                if (not signed_in(ns) or current!=title or action!='add'
                        or node['backendDOMNodeId']!=final['backendDOMNodeId']):
                    raise NotReady
            except NotReady:
                raise Halt('Перед отправкой состояние просмотра изменилось. Нажатие отменено.') from None
            check_page(self.b.url(),url)
        self.sent=True
        if watched:
            self.b.activate(final,before_key=recheck)
        else:
            self.b.activate(final)
        # После нажатия повторяем только чтение. Вторая активация сняла бы закладку.
        self.sleep(1.6)
        check_page(self.b.url(),url)
        guard(list(lines(self.b.tree())))
        self.open_page(url)
        self.inspect(x,names,direct,confirm=True)
        if watched:
            # Записываем промежуточный результат до следующей навигации. Историю
            # читаем сразу для нескольких фильмов после обновления списка на IMDb.
            return WAIT_HISTORY,self.mid,title
        return 'добавлено',self.mid,title


def kp_title_url(url,x):
    p=urlsplit(url)
    return (p.scheme=='https' and p.netloc=='www.kinopoisk.ru'
            and p.path.rstrip('/')==urlsplit(x.url).path.rstrip('/'))


def kp_controls(ns,x,mode):
    """Действия только из шапки этой карточки. Отсутствие кнопки не означает удаление."""
    titles=[i for i,n in enumerate(ns) if role(n)=='heading' and prop(n,'level')==1]
    if len(titles)!=1:
        raise NotReady
    i=titles[0]
    heading=name(ns[i])
    meta=re.fullmatch(r'(.+?)\s*\(([^()]*)\)',heading)
    if not meta or not YEAR_RE.search(meta[2]):
        raise NotReady
    if (not title_key(x.title) or title_key(meta[1])!=title_key(x.title)
            or YEAR_RE.search(meta[2])[0]!=x.year):
        raise Review('Название или год на карточке Кинопоиска не совпали.')
    buttons=[]
    for n in ns[i+1:]:
        if role(n)=='heading' and prop(n,'level') in (1,2):
            break
        if role(n)=='button':
            buttons.append(n)
    if mode=='watchlist':
        found=[n for n in buttons if name(n)=='Буду смотреть']
        if len(found)==1 and enabled(found[0]):
            pressed=prop(found[0],'pressed')
            if pressed in (True,'true'):
                return 'present',found[0],None
            if pressed in (False,'false'):
                return 'absent',found[0],None
        raise NotReady
    if mode=='watched':
        # В шапке фильма и сериала есть отдельное меню. Проверяем, что балл не вернули.
        if any(name(n).startswith(('Изменить оценку','Удалить оценку')) for n in buttons):
            raise Review('У карточки снова есть оценка. Отметка просмотра сохранена.')
        stars={name(n) for n in buttons if enabled(n) and re.fullmatch(r'Оценка (10|[1-9])',name(n))}
        menus=[n for n in buttons if name(n)=='Меню действий']
        if len(menus)!=1 or not enabled(menus[0]) or stars!={'Оценка '+str(i) for i in range(1,11)}:
            raise NotReady
        menu=menus[0]
        toggles=[n for n in buttons if name(n) in ('Просмотрен','Просмотрено')]
        if not toggles:
            return 'closed',menu,None
        if len(toggles)!=1 or not enabled(toggles[0]) or buttons.index(toggles[0])<=buttons.index(menu):
            raise NotReady
        target=toggles[0]
        pressed=prop(target,'pressed')
        if pressed in (True,'true'):
            return 'present',menu,target
        if pressed in (False,'false'):
            return 'absent',menu,target
        raise NotReady
    if mode!='read-rating' and (mode!='ratings' or type(x.score)!=int or not 1<=x.score<=10):
        raise Halt('Не подтверждён режим снятия оценки.')
    edits=[n for n in buttons if re.fullmatch(r'Изменить оценку (10|[1-9])',name(n))]
    remove=[n for n in buttons if name(n)=='Удалить оценку']
    stars=[n for n in buttons if re.fullmatch(r'Оценка (10|[1-9])',name(n))]
    if not edits and not remove and {name(n) for n in stars if enabled(n)}=={'Оценка '+str(k) for k in range(1,11)}:
        return 'absent',None,None
    if len(edits)!=1 or not enabled(edits[0]) or len(remove)>1 or stars:
        raise NotReady
    if mode=='read-rating':
        return 'present',edits[0],None
    if name(edits[0])!='Изменить оценку '+str(x.score):
        raise Review('Оценка на Кинопоиске изменилась.')
    if not remove:
        return 'present',edits[0],None
    # В том же меню есть «Изменить оценку». Не трогаем одноимённые действия в других блоках.
    pos=buttons.index(edits[0])
    if ([name(n) for n in buttons[pos+1:pos+3]]!=['Изменить оценку','Удалить оценку']
            or not enabled(remove[0])):
        raise NotReady
    return 'present',edits[0],remove[0]


RATING_TTL=24*60*60


def recent_rating(checked):
    return type(checked) is int and 0<=time.time()-checked<RATING_TTL


@dataclass(frozen=True)
class ImportProof:
    entry: Entry
    mode: str
    mid: str
    title: str
    stamp: str
    warning: str=''


def require_recent_rating(checked,entry=None,mode=None):
    if isinstance(checked,ImportProof):
        if checked.entry!=entry or checked.mode!=mode:
            raise Halt('Подтверждение импорта относится к другой записи или команде.')
        return
    if not recent_rating(checked):
        raise Review('Сверка IMDb устарела. Повтори текущую команду для новой проверки.')


class GuestHeader(Halt):
    """Шапка Кинопоиска ещё может обновиться при загрузке карточки."""


class KinopoiskCardReader:
    """Чтение карточки с проверкой аккаунта, адреса, заголовка и года. Без нажатий."""
    def __init__(self,b,source,*,sleep=time.sleep,stop=requested_stop):
        self.b=b
        self.source=source
        self.mode='read-rating'
        self.sleep=sleep
        self.stop=stop
        self.sent=False

    def read(self,x):
        b=self.b
        if not kp_title_url(b.url(),x):
            raise Halt('Сменилась карточка Кинопоиска.')
        view=read_view(b,KP_ACCOUNT)
        if view.get('guest'):
            raise GuestHeader('Кинопоиск показывает «Войти». Войди в тот же профиль и повтори команду.')
        if not any(kp_id(link) for link in view.get('links',[])):
            raise NotReady
        if detect_source(b.url(),view)!=self.source.owner:
            raise Halt('Сменился аккаунт Кинопоиска.')
        ns=list(lines(b.tree()))
        if not kp_title_url(b.url(),x):
            raise Halt('Изменился адрес Кинопоиска.')
        if any(role(n) in ('dialog','alertdialog') for n in ns):
            raise Halt('Кинопоиск открыл диалог. Проверь его вручную.')
        return kp_controls(ns,x,self.mode)

    def wait(self,x,*,menu=False,removed=False):
        last=None
        guest=False
        for _ in range(28):
            if not self.sent and self.stop():
                raise KeyboardInterrupt
            try:
                state,primary,delete=self.read(x)
                guest=False
                if (menu and delete is None) or (removed and state!='absent'):
                    raise NotReady
                signature=(state,*((n.get('backendDOMNodeId'),name(n)) if n else None for n in (primary,delete)))
                if last==signature:
                    return state,primary,delete
                last=signature
            except GuestHeader:
                # Ждём только при чтении. Перед нажатием read() по-прежнему
                # прерывает действие сразу, если аккаунт не подтверждён.
                guest=True
                last=None
            except NotReady:
                last=None
            self.sleep(.45)
        if guest:
            raise GuestHeader('Кинопоиск не подтвердил вход. Войди в тот же профиль и повтори команду.')
        raise Halt('Не удалось однозначно определить состояние на Кинопоиске. Проверь страницу и отчёт.')

    def open(self,x):
        previous=self.b.url()
        self.b.go(x.url)
        for _ in range(12):
            current=self.b.url()
            if kp_title_url(current,x):
                return
            if current not in (previous,'about:blank'):
                break
            self.sleep(.35)
        raise Halt('Не подтверждён адрес фильма или сериала Кинопоиска.')


class KinopoiskCleaner(KinopoiskCardReader):
    def __init__(self,b,source,*,sleep=time.sleep,stop=requested_stop,watched=False):
        super().__init__(b,source,sleep=sleep,stop=stop)
        self.mode='watched' if watched else source.mode

    def press(self,x,button,*,delete,checked=None):
        def recheck():
            try:
                state,primary,remove=self.read(x)
            except NotReady:
                raise Halt('Карточка изменилась перед нажатием.') from None
            target=remove if delete and self.mode in ('ratings','watched') else primary
            expected='closed' if self.mode=='watched' and not delete else 'present'
            if (state!=expected or not target or name(target)!=name(button)
                    or target['backendDOMNodeId']!=button['backendDOMNodeId']):
                raise Halt('Кнопка изменилась перед нажатием. Остановлено.')
            if self.stop():
                raise KeyboardInterrupt
            if delete and (self.source.mode=='ratings' or isinstance(checked,ImportProof)):
                require_recent_rating(checked,x,self.mode)
            self.sent=self.sent or delete
        self.b.activate(button,before_key=recheck)

    def remove(self,x,*,checked=None):
        try:
            return self.remove_once(x,checked=checked)
        except GuestHeader:
            print('Пауза · Кинопоиск не подтверждает вход. Войди в тот же аккаунт в рабочем окне.')
            if login_source(self.b,self.source.owner,sleep=self.sleep)!=self.source.owner:
                raise Halt('Изменился профиль Кинопоиска.')
            if self.sent:
                print('Нажатие уже отправлено. Проверяю только результат.')
                return self.confirm_removed(x)
            print('Нажатия ещё не было. Продолжаю с той же карточки.')
            return self.remove_once(x,checked=checked)

    def remove_once(self,x,*,checked=None):
        self.sent=False
        if self.source.mode=='ratings' or isinstance(checked,ImportProof):
            require_recent_rating(checked,x,self.mode)
        self.open(x)
        state,primary,delete=self.wait(x)
        if self.mode=='watched' and state=='closed':
            self.press(x,primary,delete=False)
            state,primary,delete=self.wait(x,menu=True)
        if state!='present':
            raise Review('В Кинопоиске запись уже отсутствует.')
        if self.mode=='watched':
            self.press(x,delete,delete=True,checked=checked)
            self.sleep(1.5)
            return self.confirm_removed(x)
        if self.mode=='ratings':
            if delete is None:
                self.press(x,primary,delete=False)
                _,_,delete=self.wait(x,menu=True)
            target=delete
        else:
            target=primary
        self.press(x,target,delete=True,checked=checked)
        # Никогда не повторяем переключение, даже если ответ потерялся.
        self.sleep(1.5)
        self.wait(x,removed=True)
        return self.confirm_removed(x)

    def confirm_removed(self,x):
        # После нажатия допустимо открыть меню, но нельзя повторить переключение.
        self.open(x)
        self.sleep(1)
        if self.mode=='watched':
            state,primary,_=self.wait(x)
            if state=='closed':
                self.press(x,primary,delete=False)
                state,_,_=self.wait(x,menu=True)
            return state=='absent'
        self.wait(x,removed=True)
        return True


class Cancelled(Exception):
    """Возврат в меню."""


def report_path(home,source,destination,audit):
    if not IMDB_OWNER.fullmatch(destination):
        raise Halt('Не подтверждён профиль IMDb.')
    key=hashlib.sha256((source.owner+'|'+destination).encode('ascii')).hexdigest()[:24]
    return home/'results'/key/source.mode/('check' if audit else 'import')


class Report:
    MAP_COLUMN='ID из справочника или match'

    def __init__(self,folder,items,mode,*,index=None):
        self.folder=Path(folder)
        self.folder.mkdir(parents=True,exist_ok=True)
        self.path=self.folder/(mode+'.csv')
        self.items=items
        self.mode=mode
        self.results={}
        self.carried=set()
        self.checked_at=None
        self.cautions=None
        self.mapping=None if index is None else {x.kp:index[x.kp][0] for x in items if x.kp in index}
        self.aliases={x.kp:index[x.kp][1] for x in items if index and x.kp in index and index[x.kp][1]}
        self.conflicts={kp for kp,mid in (self.mapping or {}).items() if not mid}
        self.existing=EXISTING[mode]
        self.ok={'добавлено',self.existing}

    def log(self,s):
        print(s,flush=True)
        with (self.folder/'log.txt').open('a',encoding='utf-8') as f:
            f.write(datetime.now().strftime('%Y-%m-%d %H:%M:%S')+'  '+s+'\n')

    def save(self):
        header=('ID КП','Название','Год','Тип','Оценка КП','ID IMDb','Статус','Подробности','Кинопоиск','IMDb')
        if self.mapping is not None:
            header+=(self.MAP_COLUMN,)
        if self.checked_at is not None:
            header+=('Начало сверки (местное время)',)
        if self.cautions is not None:
            header+=('Предупреждение из предыдущей сверки',)
        rows=[]
        for x in self.items:
            state,ident,note=self.results.get(x.kp,('в очереди','',''))
            row=(x.kp,x.title,x.year,x.kind,x.score or '',ident,state,note,x.url,
                 SITE+'/title/'+ident+'/' if ident else '')
            if self.mapping is not None:
                row+=(self.mapping.get(x.kp,''),)
            if self.checked_at is not None:
                stamp=self.checked_at.get(x.kp)
                row+=(datetime.fromtimestamp(stamp).isoformat(' ',timespec='seconds') if stamp else '',)
            if self.cautions is not None:
                row+=(self.cautions.get(x.kp,''),)
            rows.append(row)
        save_table(self.path,header,rows)

    @staticmethod
    def same_entry(d,row):
        return (d.get('Название')==safe(row.title) and d.get('Тип')==row.kind
                and d.get('Год')==row.year and d.get('Кинопоиск')==row.url
                and d.get('Оценка КП')==str(row.score or ''))

    def partial(self,path,states,*,include_complete=False):
        """None означает завершённую сверку. Незавершённую восстанавливаем по ID, не по позиции."""
        with path.open(encoding='utf-8-sig',newline='') as f:
            data=list(csv.DictReader(f,delimiter=';',strict=True))
        if not include_complete and not any(d.get('Статус') in ('в очереди','не подтверждено') for d in data):
            return None
        current={x.kp:x for x in self.items}
        seen=set()
        done={}
        for d in data:
            kp=d.get('ID КП')
            if not kp or kp in seen or None in d or None in d.values():
                raise ValueError('Повреждён отчёт')
            seen.add(kp)
            state=d.get('Статус')
            if state not in states or kp not in current or kp in self.conflicts or not self.same_entry(d,current[kp]):
                continue
            mid=d.get('ID IMDb','')
            note=d.get('Подробности','')
            if mid:
                if not TITLE_ID.fullmatch(mid) or d.get('IMDb')!=SITE+'/title/'+mid+'/':
                    continue
            elif state not in ('пропуск','проверить') or d.get('IMDb'):
                continue
            mapped=(self.mapping or {}).get(kp,'')
            # В 5.1.0 в отчёте был только конечный ID IMDb.
            if d.get(self.MAP_COLUMN,mapped)!=mapped or (mapped and mapped!=mid):
                continue
            if not note or (state=='к удалению' and not title_key(note)):
                continue
            if note.startswith("'") and safe(note[1:])==note:
                note=note[1:]
            done[kp]=(state,mid,note)
        return done

    def restore(self,overrides,*,rescan=False):
        if not self.path.is_file():
            return
        current={x.kp:x for x in self.items}
        with self.path.open(encoding='utf-8-sig',newline='') as f:
            data=list(csv.DictReader(f,delimiter=';',strict=True))
        interrupted=any(d.get('Статус') in ('в очереди','не подтверждено') for d in data)
        for d in data:
            row=current.get(d.get('ID КП'))
            mid=d.get('ID IMDb','')
            state=d.get('Статус')
            note=d.get('Подробности','')
            if not row or not self.same_entry(d,row) or overrides.get(row.kp,mid)!=mid:
                continue
            if mid and (not TITLE_ID.fullmatch(mid) or d.get('IMDb')!=SITE+'/title/'+mid+'/'):
                continue
            if self.mode=='watched':
                # В 5.4.0 этот этап начинался только после подтверждения Watched
                # на заново открытой карточке. Другие ошибки так не восстанавливаем.
                if mid and (state==WAIT_HISTORY or state=='не подтверждено' and note==HISTORY_STAGE):
                    self.results[row.kp]=(WAIT_HISTORY,canonical_id(mid),note or row.title)
                    self.carried.add(row.kp)
                    continue
                if interrupted and not rescan and state=='проверить' and note and (mid or not d.get('IMDb')):
                    self.results[row.kp]=(state,mid,note)
                    continue
            if not rescan and mid and state in self.ok:
                if note.startswith("'") and safe(note[1:])==note:
                    note=note[1:]
                self.results[row.kp]=(self.existing,canonical_id(mid),note or 'Подтверждено в прошлом запуске')

    def waiting(self):
        return {kp:mid for kp,(state,mid,_) in self.results.items() if state==WAIT_HISTORY}

    def confirm_visible(self,ids):
        waiting=self.waiting()
        confirmed=0
        for kp,mid in waiting.items():
            if mid in ids:
                state=self.existing if kp in self.carried else 'добавлено'
                self.results[kp]=(state,mid,'ID подтверждён в Your watch history')
                confirmed+=1
        if confirmed:
            self.save()
        self.log(f'История IMDb · видно ID {len(ids)}, подтверждено {confirmed} из {len(waiting)}, '
                 f'ожидают {len(waiting)-confirmed}.')

    def summary(self):
        states=[x[0] for x in self.results.values()]
        self.log('Добавлено %d. Уже было %d. Можно добавить %d. Расхождения %d. Проверить %d. В очереди %d.' %
                 (states.count('добавлено'),states.count(self.existing),
                  states.count('можно добавить'),states.count('расхождение'),
                  states.count('проверить')+states.count('не подтверждено'),len(self.items)-len(states)))
        if WAIT_HISTORY in states:
            self.log(f'Ожидают подтверждения в истории IMDb · {states.count(WAIT_HISTORY)}. '
                     'Сохранены отдельно. Повтори import-watched для сверки без повторного нажатия.')


def finish_history(site,report,stop):
    """Дожидаемся обновления истории только в конце, без остановки на каждом фильме."""
    for delay in (0,3,9):
        if not report.waiting():
            break
        if delay:
            report.log(f'История ещё не подтвердила все ID. Повторю чтение через {delay} с.')
        for _ in range(delay):
            if stop():
                return False
            site.sleep(1)
        if stop():
            return False
        report.confirm_visible(site.read_history())
    return True


class LookupTab:
    """Отдельная сессия CDP. Разрешены только открытие источника и поиск."""
    def __init__(self,browser,target):
        self.browser=browser
        self.session=browser.call('Target.attachToTarget',{'targetId':target,'flatten':True})['sessionId']
        self.cancelled=threading.Event()

    def sleep(self,delay):
        if self.cancelled.wait(delay):
            raise Cancelled

    def cmd(self,method,**params):
        if self.cancelled.is_set():
            raise Cancelled
        if (method not in ('Page.getFrameTree','Accessibility.getFullAXTree') and
                not (method=='Runtime.evaluate' and params.get('expression') in (KP_ORIGINAL,SEARCH_VIEW)
                     and params==dict(expression=params['expression'],returnByValue=True))):
            raise BrowserError('Неизвестная операция в фоновой вкладке.')
        return self.browser.call(method,params,session=self.session)

    url=Browser.url
    tree=Browser.tree

    def go(self,url):
        if self.cancelled.is_set():
            raise Cancelled
        parts=urlsplit(url)
        if not (re.fullmatch(r'https://www\.kinopoisk\.ru/(?:film|series)/[0-9]{1,10}/',url)
                or url.startswith(SITE+'/find/?') and set(parse_qs(parts.query))=={'q','s'}
                and parse_qs(parts.query)['s']==['tt']):
            raise BrowserError('Неизвестный адрес для фонового поиска.')
        result=self.browser.call('Page.navigate',{'url':url},session=self.session,timeout=20)
        if result.get('errorText') or result.get('isDownload'):
            raise BrowserError('Фоновый поиск недоступен.')


class LookupPipeline:
    """Готовит одно соответствие вперёд. Карточку открывает только основная вкладка."""
    def __init__(self,site,reader,log):
        self.main=site
        self.reader=reader
        self.log=log
        self.pool=ThreadPoolExecutor(max_workers=1,thread_name_prefix='imdb-lookup')
        self.following=None
        self.future=None
        self.enabled=True
        self.hits=0

    def resolve(self,x,index):
        prepared=None
        if self.future is not None:
            row,task=self.future
            self.future=None
            try:
                if row!=x:
                    raise BrowserError('Список изменился.')
                prepared=task.result()
                self.hits+=1
            except IncompleteRead:
                # Повторный поиск в основной вкладке сохраняет проверку входа.
                pass
            except BrowserError:
                self.enabled=False
                self.log('Фоновая вкладка недоступна. Продолжаю последовательно.')
        following=self.following
        if (self.enabled and following and following.year and following.kp not in index
                and following.kp not in self.main.preview):
            self.future=following,self.pool.submit(self.reader.resolve,following,index)
        if prepared is not None:
            return prepared
        return self.main.resolve(x,index)


@contextmanager
def parallel_lookup(site,report,index,limit):
    b=site.b
    log=report.log
    if not site.fast or not isinstance(b,Browser) or limit==1 or site.choice_home is not None:
        yield
        return
    pending=[x for x in report.items if x.kp not in report.results]
    if not any(x.kp not in index and x.kp not in site.preview for x in pending[1:]):
        yield
        return
    target=None
    pipeline=None
    try:
        try:
            target=b.call('Target.createTarget',{'url':'about:blank','background':True})['targetId']
            tab=LookupTab(b,target)
            reader=ImportSite(tab,site.mode,audit=True,sleep=tab.sleep)
            reader.fast=reader.lookup_only=True
            pipeline=LookupPipeline(site,reader,log)
            site.pipeline=pipeline
            log('Ускоренный поиск · одна фоновая вкладка только для чтения.')
        except BrowserError:
            if b.closed:
                raise
            log('Фоновый поиск недоступен. Продолжаю последовательно.')
        yield
    finally:
        site.pipeline=None
        if pipeline:
            pipeline.reader.b.cancelled.set()
        if target and not b.closed:
            try:
                b.call('Target.closeTarget',{'targetId':target},timeout=4)
            except BrowserError:
                pass
        if pipeline:
            pipeline.pool.shutdown(wait=True,cancel_futures=True)
            log(f'Подготовлено соответствий в фоне · {pipeline.hits}.')


def transfer(site,report,index,limit=0,stop=requested_stop):
    with parallel_lookup(site,report,index,limit):
        return run_transfer(site,report,index,limit,stop)


def run_transfer(site,report,index,limit,stop):
    processed=failed=misses=0
    # Лимит расходуется при отправке, даже если список IMDb обновится позже.
    added=sum(v[0] in ('добавлено',WAIT_HISTORY) and kp not in report.carried
              for kp,v in report.results.items())
    report.save()
    try:
        if report.waiting():
            if stop():
                return False
            report.confirm_visible(site.read_history(just_verified=True))
        queue_items=[(i,x) for i,x in enumerate(report.items,1) if x.kp not in report.results]
        for pos,(i,x) in enumerate(queue_items):
            if stop():
                return False
            if limit and added>=limit:
                report.log('Достигнут заданный предел добавлений.')
                break
            if misses>=5:
                report.log('Пять неоднозначных или отсутствующих совпадений. Проверяю профиль и продолжаю поиск.')
            if misses>=5 or processed and processed%15==0:
                site.verify()
                misses=0
                if report.waiting():
                    report.confirm_visible(site.read_history(just_verified=True))
            score=f' · {x.score}/10' if x.score else ''
            report.log(f'[{i}/{len(report.items)}] {x.title} ({x.year}) · {x.kind}{score}')
            if site.pipeline:
                ahead=pos+1<len(queue_items) and (not limit or added+1<limit) and failed<4
                site.pipeline.following=queue_items[pos+1][1] if ahead else None
            try:
                try:
                    state,mid,note=site.process(x,index,site.audit)
                except MatchMiss as reason:
                    if site.choice_home is None or site.sent:
                        raise
                    index[x.kp]=site.select_title(x,reason)
                    if report.mapping is not None:
                        report.mapping[x.kp]=index[x.kp][0]
                    state,mid,note=site.process(x,index,site.audit)
                added+=int(state in ('добавлено',WAIT_HISTORY))
                failed=misses=0
            except Review as e:
                site.diagnostics(report.folder)
                if site.sent:
                    report.results[x.kp]=('не подтверждено',site.mid,str(e))
                    report.save()
                    raise Halt('После нажатия не удалось сверить карточку. Повторная отправка отменена.') from None
                state,mid,note='проверить',site.mid,str(e)
                if (site.fast or site.choice_home is not None) and isinstance(e,MatchMiss):
                    misses+=1
                    failed=0
                else:
                    failed+=1
                    misses=0
            except (Halt,BrowserError,KeyboardInterrupt):
                report.results[x.kp]=('не подтверждено',site.mid,site.stage)
                report.save()
                raise
            report.results[x.kp]=(state,mid,note)
            report.save()
            report.log('    '+state+' · '+(mid+' · ' if mid else '')+note)
            if failed>=5:
                raise Halt('Пять пропусков подряд. Проверь вход, язык и отчёт.')
            processed+=1
            site.sleep(.15 if site.fast else .9)
        return finish_history(site,report,stop) if report.waiting() else True
    finally:
        report.summary()


def match_records(home):
    path=home/'matches.csv'
    if not path.is_file():
        return {}
    with path.open(encoding='utf-8-sig',newline='') as f:
        data={}
        for row in csv.DictReader(f,delimiter=';',strict=True):
            kp,imdb=row.get('kp',''),row.get('imdb','')
            if not re.fullmatch('[1-9][0-9]{0,9}',kp or '') or not TITLE_ID.fullmatch(imdb or ''):
                raise Halt('Проверь локальный файл '+str(path))
            extra=[]
            for col in ('title','year','kind','alias'):
                s=row.get(col) or ''
                extra.append(s[1:] if s.startswith("'") and safe(s[1:])==s else s)
            data[kp]=(canonical_id(imdb),*extra)
        return data


def read_matches(home):
    return {kp:d[0] for kp,d in match_records(home).items()}


def set_match(home,kp,imdb,*,selected=None):
    if not re.fullmatch('[1-9][0-9]{0,9}',kp) or not (imdb=='clear' or TITLE_ID.fullmatch(imdb)):
        raise Halt('Формат команды — match <числовой ID КП> <tt и 7–9 цифр или clear>.')
    matches=match_records(home)
    if imdb=='clear':
        matches.pop(kp,None)
    else:
        details=('','','','')
        if selected:
            x,title=selected
            if x.kp!=kp or not title_key(title):
                raise Halt('Не подтверждена пара названий.')
            details=(x.title,x.year,x.kind,title)
        matches[kp]=(canonical_id(imdb),*details)
    home.mkdir(parents=True,exist_ok=True)
    save_table(home/'matches.csv',('kp','imdb','title','year','kind','alias'),
               [(k,*v) for k,v in sorted(matches.items())])
    print('Локальные соответствия обновлены.')


def prompt(message,allowed,ask=input):
    while True:
        value=ask(message).strip().lower()
        if value in {'q','й','quit','back','cancel','exit'}:
            raise Cancelled
        if value in allowed:
            return value
        print('Допустимые команды — '+', '.join(allowed)+', back.')


LINK_FIELDS=('ID КП','Название','Год','Тип','ID IMDb','Название IMDb')


def title_links(items,log,path=None):
    """Локальный словарь заголовков, без оценок, истории и данных профилей."""
    path=path or Path(__file__).with_name('title-links.csv')
    if not path.is_file():
        return {}
    current={x.kp:x for x in items}
    out={}
    try:
        with path.open(encoding='utf-8-sig',newline='') as f:
            data=csv.DictReader(f,delimiter=';',strict=True)
            if data.fieldnames!=list(LINK_FIELDS):
                raise ValueError('Неверные столбцы')
            for d in data:
                kp=d['ID КП']
                x=current.get(kp)
                if not x or None in d or None in d.values():
                    continue
                if (d['Название']!=safe(x.title) or d['Год']!=x.year or d['Тип']!=x.kind
                        or not TITLE_ID.fullmatch(d['ID IMDb']) or not title_key(d['Название IMDb'])):
                    continue
                value=(canonical_id(d['ID IMDb']),d['Название IMDb'])
                if out.setdefault(kp,value)!=value:
                    out[kp]=('','')
    except (ValueError,OSError,csv.Error) as e:
        log('Не удалось прочитать title-links.csv · '+str(e))
        return {}
    log(f'title-links.csv · найдено локальных связей {sum(bool(v[0]) for v in out.values())}.')
    return out


def saved_titles(home,source,owner,items,log):
    """Из прошлых успехов берём название и ID. Статус и балл между режимами не переносятся."""
    root=report_path(home,source,owner,True).parents[1]
    wanted={x.kp:x for x in items}
    out={}
    for mode in SOURCE_PATH:
        for stage in ('import','check'):
            path=root/mode/stage/(mode+'.csv')
            if not path.is_file():
                continue
            try:
                with path.open(encoding='utf-8-sig',newline='') as f:
                    rows=list(csv.DictReader(f,delimiter=';',strict=True))
                if len({r['ID КП'] for r in rows})!=len(rows):
                    continue
                valid={EXISTING[mode],'добавлено' if stage=='import' else 'можно добавить'}
                for d in rows:
                    kp=d['ID КП']
                    x=wanted.get(kp)
                    if not x or None in d or None in d.values() or d['Статус'] not in valid:
                        continue
                    mid=d['ID IMDb']
                    title=d['Подробности']
                    if (d['Год']!=x.year or d['Тип']!=x.kind or d['Название']!=safe(x.title) or
                            d['Кинопоиск']!=x.url or not TITLE_ID.fullmatch(mid) or
                            d['IMDb']!=SITE+'/title/'+mid+'/' or d.get(Report.MAP_COLUMN) not in ('',None,mid)
                            or title.startswith(('Подтверждено в прошлом запуске','ID подтверждён в '))
                            or not title_key(title)):
                        continue
                    if title.startswith("'") and safe(title[1:])==title:
                        title=title[1:]
                    pair=canonical_id(mid),title
                    if out.setdefault(kp,pair)[0]!=pair[0]:
                        out[kp]=('','')
            except (OSError,csv.Error,ValueError,KeyError,TypeError):
                log('Пропускаю нечитаемый отчёт · '+str(path))
    return out


def make_index(home,cmd,items,overrides,done,log,*,source=None,owner=None):
    links=title_links(items,log)
    prior=saved_titles(home,source,owner,items,log) if source and owner else {}
    choices=match_records(home) if overrides else {}
    catalog={}
    if not cmd.no_catalog and any(x.kp not in overrides and x.kp not in done and
                                  (cmd.cleanup or x.kp not in links) for x in items):
        catalog=public_ids(home,log,fast=cmd.fast)
    index={}
    reused=0
    for x in items:
        kp=x.kp
        manual=overrides.get(kp)
        choice=choices.get(kp)
        if manual and choice and choice[4]:
            if choice[:4]!=(manual,x.title,x.year,x.kind):
                index[kp]=('','')
            else:
                index[kp]=(manual,choice[4])
            continue
        public=catalog.get(kp)
        hints=[m[kp] for m in (links,prior) if kp in m]
        ids={mid for mid,_ in hints}
        if public:
            ids.add(public)
        if not manual and (len(ids)>1 or '' in ids):
            index[kp]=('','')
            continue
        mid=manual or public or next(iter(ids),None)
        if not mid:
            continue
        names=[name for ident,name in hints if ident==mid]
        # Одного CSV или старого отчёта недостаточно для очистки. Ищем
        # независимую связь по ID либо совпадение словаря и успешной сверки.
        corroborated=manual or public or len(names)==2 and len(title_keys(names))==1
        if cmd.cleanup and not corroborated:
            # Подсказка из подтверждённого отчёта той же пары профилей.
            # Обычно это фильм с названием в транслитерации. Не передаём
            # псевдоним в проверку, поэтому год должен совпадать точно.
            if (kp in prior and prior[kp][0]==mid and romanized_title(x.title) and
                    title_key(prior[kp][1])==title_key(romanized_title(x.title))):
                index[kp]=(mid,'')
            continue
        alias=names[0] if names and len(title_keys(names))==1 else ''
        if cmd.cleanup and alias:
            reused+=1
        index[kp]=(mid,alias)
    if reused:
        log(f'Для очистки найдено проверенных пар ID с названием IMDb · {reused}. Баллы и отметки сверю отдельно.')
    return index


def matching_watch(site,x,index):
    """Читаем Watched в шапке указанного фильма, без поиска и без действий на IMDb."""
    if not site.audit or site.mode!='watched' or not site.owner or x.score is not None:
        raise Halt('Не подтверждён режим сверки просмотров IMDb.')
    mid,alias=index[x.kp]
    if not TITLE_ID.fullmatch(mid) or not x.year:
        raise Review('Нет точного ID IMDb или года.')
    site.mid=mid
    site.strict=True
    site.linked=bool(alias)
    names=[x.title,alias,romanized_title(x.title)]
    url=SITE+'/title/'+mid+'/'
    site.stage='сверка отметки Watched'
    try:
        site.open_page(url)
        try:
            state,_,title=site.inspect(x,names,False)
        except DifferentName as exc:
            # В старых watched.csv вместо названия могло сохраниться сообщение
            # «ID подтверждён». Проверяем варианты на IMDb для этого же ID.
            check_page(site.b.url(),url)
            if not site.matches_aka(mid,names):
                original=site.original(x)
                if (not original or title_key(original)!=title_key(exc.title)
                        or site.kp_link and site.kp_link!=mid):
                    raise
            names.append(exc.title)
            site.open_page(url)
            state,_,title=site.inspect(x,names,False)
        if state!='in':
            site.sleep(1.3)
            state,_,title=site.inspect(x,names,False)
        if state!='in' or not title_key(title):
            raise Review('IMDb не подтвердил отметку Watched.')
        site.check_identity(require_id=True)
        check_page(site.b.url(),url)
        return mid,title
    except DifferentTitle as exc:
        raise Review(str(exc)) from None


def matching_destination(site,x,index):
    """Строгое сопоставление карточки с записью в текущем профиле IMDb."""
    if not site.audit or site.mode not in ('ratings','watchlist') or not site.owner:
        raise Halt('Очистка требует входа в IMDb в режиме чтения.')
    state,mid,title=site.process(x,index,True,strict=True)
    wanted='совпадает' if site.mode=='ratings' else 'уже в списке'
    if state!=wanted:
        reason='Нет записи в IMDb' if state=='можно добавить' else state+' · '+title
        raise Review(reason)
    if not TITLE_ID.fullmatch(mid or '') or not title_key(title):
        raise Review('Нет точного ID и названия IMDb.')
    site.check_identity(require_id=True)
    check_page(site.b.url(),SITE+'/title/'+mid+'/')
    if site.mode=='ratings':
        return mid,title
    site.sleep(.6)
    status,_,again=site.inspect(x,[title],False)
    if status!='in' or again!=title:
        raise Review('Состояние IMDb изменилось при проверке.')
    return mid,title


RATING_STATES={'к удалению','пропуск'}


def legacy_ratings(report,source,owner):
    """5.1.x не хранила время в CSV. Ищем исходное чтение в журнале, а не дату копии."""
    items={x.kp:x for x in report.items}
    latest=None
    recovered={}
    for path in sorted(report.folder.parent.glob('*/plan.csv'),reverse=True):
        result=path.with_name('result.csv')
        if latest is not None and result.exists():
            break
        try:
            meta=json.loads(path.with_name('backup.json').read_text(encoding='utf-8-sig'))
            if (meta.get('source')!=source.url or meta.get('imdb')!=owner
                    or meta.get('mode')!='ratings' or meta.get('rating_cache')):
                break
            entries=meta['entries']
            rows=report.partial(result if result.exists() else path,RATING_STATES,include_complete=True)
            if latest is None:
                # В 5.1.0 каждая попытка начиналась с нуля, поэтому учитываем и предыдущие.
                latest=rows if 'limit' in meta or result.exists() else None
            log=path.with_name('log.txt').read_text(encoding='utf-8-sig').splitlines()
            for line,following in zip(log,log[1:]):
                m=re.fullmatch(r'(.{19})  \[(\d+)/(\d+)\] (.*)',line)
                if not m or int(m[3])!=len(entries) or not 1<=int(m[2])<=len(entries):
                    continue
                entry=entries[int(m[2])-1]
                kp=entry['kp']
                x=items.get(kp)
                row=rows.get(kp)
                if (not x or not row or kp in recovered or (latest is not None and latest.get(kp)!=row)
                        or entry!=dict(vars(x),url=x.url) or m[4]!=f'{x.title} ({x.year})'
                        or following[19:]!='      '+' · '.join(row)):
                    continue
                checked=int(datetime.strptime(m[1],'%Y-%m-%d %H:%M:%S').timestamp())
                if recent_rating(checked):
                    recovered[kp]=(checked,row)
            if latest is not None and len(recovered)==len(latest):
                break
        except (OSError,ValueError,TypeError,AttributeError,KeyError,OverflowError,csv.Error):
            break
    return recovered


class RatingChecks:
    """Локальная сверка одной пары аккаунтов. План CSV служит только для просмотра."""
    def __init__(self,report,source,owner,rescan,*,watched_seed=None):
        self.path=report.folder.parent/'ratings-cache.json'
        self.scope=[source.url,owner,'ratings' if watched_seed is None else 'watched',1]
        self.keys={x.kp:[vars(x),report.mapping.get(x.kp,''),report.aliases.get(x.kp,''),
                         x.kp in report.conflicts] for x in report.items}
        self.rows={}
        if not rescan:
            if not self.path.exists():
                self.rows=legacy_ratings(report,source,owner) if watched_seed is None else dict(watched_seed)
            else:
                try:
                    self.rows=self.load()
                except (OSError,ValueError,KeyError,TypeError):
                    report.log('Не удалось прочитать сохранённую сверку. Проверю оценки заново.')
        # Удаляем устаревшие строки и фиксируем --rescan до первой сетевой проверки.
        self.save()

    def load(self):
        data=json.loads(self.path.read_text(encoding='utf-8-sig'))
        if not isinstance(data,dict):
            raise ValueError
        digest=data.pop('sha256')
        if self.digest(data)!=digest or data['scope']!=self.scope or not isinstance(data['rows'],dict):
            raise ValueError
        valid={}
        for kp,(key,checked,row) in data['rows'].items():
            current=self.keys.get(kp)
            if not current or current[3] or not recent_rating(checked):
                continue
            state,mid,note=row
            # В 5.x не учитывались перевод и конфликт справочников. Сохраняем
            # только прежние успехи для того же ID и проверенного названия.
            if key!=current and not (key==current[:2] and state=='к удалению' and
                                     (not current[2] or current[2]==note)):
                continue
            if (state not in RATING_STATES or not isinstance(note,str) or not note
                    or not isinstance(mid,str) or mid and not TITLE_ID.fullmatch(mid)):
                continue
            if state=='к удалению' and (not mid or not title_key(note) or current[1] and current[1]!=mid):
                continue
            valid[kp]=(checked,(state,mid,note))
        return valid

    @staticmethod
    def digest(data):
        # Контроль случайной правки файла, включая время проверки.
        return hashlib.sha256(json.dumps(data,sort_keys=True).encode()).hexdigest()

    def save(self):
        data=dict(scope=self.scope,rows={k:[self.keys[k],t,row] for k,(t,row) in self.rows.items()})
        data['sha256']=self.digest(data)
        atom_text(self.path,json.dumps(data,ensure_ascii=False))

    def take(self,kp,mid,title):
        checked,row=self.rows.pop(kp,(None,None))
        if row!=('к удалению',mid,title):
            raise Halt('Изменилось сохранённое совпадение. Очистка остановлена.')
        # После потери ответа старую сверку уже нельзя использовать повторно.
        self.save()
        return checked


def unfinished_plan(report,source,owner,cmd):
    """Планы 5.1.0 могли начать с нуля несколько раз подряд. Ищем наибольший прогресс."""
    best={}
    for path in sorted(report.folder.parent.glob('*/plan.csv'),reverse=True):
        if (path.parent/'result.csv').exists():
            break
        try:
            meta=json.loads((path.parent/'backup.json').read_text(encoding='utf-8-sig'))
            if (not isinstance(meta,dict) or meta.get('source')!=source.url
                    or meta.get('imdb')!=owner or meta.get('mode')!=source.mode):
                continue
            if meta.get('limit',cmd.limit)!=cmd.limit:
                continue
            done=report.partial(path,{'к удалению','пропуск'})
        except (OSError,ValueError,csv.Error) as e:
            report.log('Не удалось прочитать предыдущую сверку · '+str(e))
            continue
        if done is None:
            break
        done={k:r for k,r in done.items() if not (k in report.aliases and r[0]=='пропуск')}
        if len(done)>len(best):
            best=done
        # Новый план уже содержит восстановленные строки, в том числе после --rescan.
        if 'limit' in meta:
            break
    return best


WAIT_LIBRARY='снято на карточке'


def import_events(path):
    """Связываем результат с предыдущей строкой журнала, включая год, тип и балл."""
    events={}
    previous=''
    with path.open(encoding='utf-8-sig') as f:
        for line in f:
            line=line.rstrip('\r\n')
            m=re.fullmatch(r'(\d{4}-\d\d-\d\d \d\d:\d\d:\d\d)      (.+?) · (tt\d{7,9}) · (.+)',line)
            if m and previous:
                events.setdefault((previous,m[3]),[]).append((m[2],m[4],m[1]))
            start=re.fullmatch(r'.{19}  \[\d+/\d+\] (.+)',line)
            previous=start[1] if start else ''
    return events


def confirmed_imports(home,source,owner,cmd,items,log=print):
    """Сохранённый импорт той же пары профилей. Не открывает сайты и не меняет файлы."""
    if not cmd.cleanup or cmd.rescan:
        return None
    mode=cmd.action.split('-')[1]
    root=report_path(home,Source(source.owner,mode),owner,False)
    path=root/(mode+'.csv')
    if not path.is_file() or not (root/'log.txt').is_file():
        return None
    try:
        with path.open(encoding='utf-8-sig',newline='') as f:
            reader=csv.DictReader(f,delimiter=';',strict=True)
            columns={'ID КП','Название','Год','Тип','Оценка КП','ID IMDb','Статус','Подробности','Кинопоиск','IMDb'}
            if not columns.issubset(reader.fieldnames or ()) or len(set(reader.fieldnames))!=len(reader.fieldnames):
                raise ValueError
            data=list(reader)
        if (len({d['ID КП'] for d in data})!=len(data)
                or any(not d['ID КП'] or None in d or None in d.values() for d in data)):
            raise ValueError
        events=import_events(root/'log.txt')
        if not events:
            return None
    except (OSError,csv.Error,ValueError):
        raise Halt('Повреждён отчёт импорта. Для проверки по текущей библиотеке IMDb добавь --rescan.') from None
    overrides=read_matches(home)
    current={x.kp:x for x in items if mode!='watched' or x.score is None}
    good={'добавлено',EXISTING[mode]}
    proofs={}
    by_mid={}
    for d in data:
        kp,mid=d['ID КП'],d['ID IMDb']
        if d['Статус'] not in good or not TITLE_ID.fullmatch(mid):
            continue
        by_mid.setdefault(canonical_id(mid),set()).add(kp)
        x=current.get(kp)
        if (not x or not Report.same_entry(d,x) or not x.year
                or d['IMDb']!=SITE+'/title/'+mid+'/' or d.get(Report.MAP_COLUMN) not in ('',None,mid)
                or overrides.get(kp,canonical_id(mid))!=canonical_id(mid)):
            continue
        label=f'{x.title} ({x.year}) · {x.kind}'+(f' · {x.score}/10' if x.score else '')
        # Само ожидание подтверждения никогда не даёт разрешения. Успешный
        # watched.csv получает эту подпись только после сверки ID с историей.
        history=mode=='watched' and d['Подробности']=='ID подтверждён в Your watch history'
        for state,title,stamp in reversed(events.get((label,mid),[])):
            if not title_key(title):
                continue
            if ((history and state==WAIT_HISTORY) or
                    (state in good and safe(title)==d['Подробности'] and
                     (d['Статус']!='добавлено' or state=='добавлено'))):
                proofs[kp]=ImportProof(x,mode,canonical_id(mid),title,stamp)
                break
    proofs={k:v for k,v in proofs.items() if len(by_mid[v.mid])==1}
    # Уже снятые и явно отсутствующие отметки не переключаем повторно, даже
    # если прерывание помешало записать изменение в локальную таблицу.
    base=report_path(home,source,owner,True).parent/('watched' if mode=='watched' else 'cleanup')
    for result in sorted(base.glob('*/result.csv'),reverse=True):
        if not proofs:
            break
        try:
            meta=json.loads(result.with_name('backup.json').read_text(encoding='utf-8-sig'))
            if (not isinstance(meta,dict) or meta.get('source')!=source.url or meta.get('imdb')!=owner
                    or meta.get('action')!=cmd.action):
                continue
            when=datetime.strptime(result.parent.name[:15],'%Y%m%d-%H%M%S').isoformat(' ',timespec='seconds')
            with result.open(encoding='utf-8-sig',newline='') as f:
                for d in csv.DictReader(f,delimiter=';',strict=True):
                    proof=proofs.get(d['ID КП'])
                    if not proof or proof.stamp>when:
                        continue
                    note=d['Подробности'] or ''
                    if (d['Статус']=='снято' or d['Статус']=='пропуск' and note.startswith((
                            'В Кинопоиске запись уже отсутствует.','Нет записи в IMDb',
                            'IMDb не подтвердил отметку Watched.', 'расхождение ·'))):
                        proofs.pop(d['ID КП'])
                    elif (d['Статус']=='пропуск' and not proof.warning
                          and note.startswith(('Проверь год выпуска','Не совпало название'))):
                        proofs[d['ID КП']]=replace(proof,warning=clean(note)[:100])
        except (ValueError,KeyError,OSError,csv.Error):
            raise Halt('Не читается результат прежней очистки. Проверь отчёты перед продолжением.') from None
    if proofs and not cmd.no_catalog:
        blocked=catalog_conflicts(home,items,{k:p.mid for k,p in proofs.items()},overrides,log)
        for kp in blocked:
            del proofs[kp]
    log(f'Подтверждено импортом · {len(proofs)} из {len(items)}. '
        f'Остальные записи не трогаю. Источник · {path}')
    return proofs


def watched_links(folder,current,overrides,log):
    """Отчёты этой пары профилей дают только кандидатов. Watched проверяется на IMDb."""
    seen=set()
    links={}
    conflicts=set()
    owners={}
    for stage in ('import','check'):
        path=folder.parent/'watched'/stage/'watched.csv'
        if not path.is_file():
            continue
        try:
            with path.open(encoding='utf-8-sig',newline='') as f:
                reader=csv.DictReader(f,delimiter=';',strict=True)
                required={'ID КП','Название','Год','Тип','Оценка КП','ID IMDb','Статус','Кинопоиск','IMDb'}
                if not required.issubset(reader.fieldnames or ()) or len(set(reader.fieldnames))!=len(reader.fieldnames):
                    raise ValueError
                rows=list(reader)
            if (any(None in d or None in d.values() or not d['ID КП'] for d in rows)
                    or len({d['ID КП'] for d in rows})!=len(rows)):
                raise ValueError
        except (OSError,csv.Error,ValueError):
            raise Halt(f'Не читается watched/{stage}/watched.csv. Очистка отменена. '
                       'Восстанови отчёт или повтори соответствующую команду.') from None
        for d in rows:
            kp=d['ID КП']
            seen.add(kp)
            if d['Статус']!=EXISTING['watched'] and not (stage=='import' and d['Статус']=='добавлено'):
                continue
            mid=d['ID IMDb']
            if (not TITLE_ID.fullmatch(mid) or d['IMDb']!=SITE+'/title/'+mid+'/'
                    or d.get(Report.MAP_COLUMN) not in ('',None,mid)):
                conflicts.add(kp)
                continue
            mid=canonical_id(mid)
            owners.setdefault(mid,set()).add(kp)
            if kp not in current:
                continue
            if (not Report.same_entry(d,current[kp]) or overrides.get(kp,mid)!=mid
                    or links.setdefault(kp,mid)!=mid):
                conflicts.add(kp)
    for ids in owners.values():
        if len(ids)>1:
            conflicts.update(ids)
    if conflicts.intersection(current):
        log(f'Пропускаю спорные соответствия в отчётах просмотров · {len(conflicts.intersection(current))}.')
    return {kp:mid for kp,mid in links.items() if kp not in conflicts},seen


def watched_history(folder,source,owner,current,overrides,log=print):
    """Сначала история просмотров. Для старых переносов без неё сохраняем путь через снятый балл."""
    unrated={x.kp:x for x in current if x.score is None}
    confirmed,seen=watched_links(folder,unrated,overrides,log)
    checks={}
    removed={}
    def table(path):
        with path.open(encoding='utf-8-sig',newline='') as f:
            data=list(csv.DictReader(f,delimiter=';',strict=True))
        by_id={row['ID КП']:row for row in data}
        if len(by_id)!=len(data) or any(None in r or None in r.values() for r in data):
            raise ValueError('Некорректные строки отчёта')
        return by_id

    for path in sorted((folder/'cleanup').glob('*/plan.csv')):
        try:
            meta=json.loads(path.with_name('backup.json').read_text(encoding='utf-8-sig'))
            if (meta['source']!=source.url or meta['mode']!='ratings' or meta['imdb']!=owner
                    or meta.get('action','clear-ratings')!='clear-ratings'):
                continue
            entries=meta['entries']
            plan=table(path)
            result=table(path.with_name('result.csv')) if path.with_name('result.csv').exists() else {}
            lines=path.with_name('log.txt').read_text(encoding='utf-8-sig').splitlines()
            # В 5.1.x время брали из самой повторной проверки, в 5.2.x — из исходного чтения.
            events={}
            for line,following in zip(lines,lines[1:]):
                m=re.fullmatch(r'(.{19})  \[\d+/\d+\] (.+)',line)
                if m and following[19:].startswith('      '):
                    events[m[2],following[25:]]=m[1]
            for entry in entries:
                kp=entry['kp']
                if kp not in unrated or kp not in plan or kp in seen:
                    continue
                v=unrated[kp]
                score=entry['score']
                x=Entry(kp,v.title,v.year,v.kind,score)
                d=plan[kp]
                mid=d.get('ID IMDb','')
                if (type(score) is not int or not 1<=score<=10 or entry!=dict(vars(x),url=x.url)
                        or not Report.same_entry(d,x) or d.get('Статус')!='к удалению'
                        or not TITLE_ID.fullmatch(mid) or d.get('IMDb')!=SITE+'/title/'+mid+'/'
                        or overrides.get(kp,mid)!=mid):
                    continue
                title=d['Подробности']
                if title.startswith("'") and safe(title[1:])==title:
                    title=title[1:]
                if not title_key(title):
                    continue
                key=(x,mid,title)
                stamp=events.get((f'{x.title} ({x.year})',f'к удалению · {mid} · {title}'))
                if stamp:
                    checks[key]=int(datetime.strptime(stamp,'%Y-%m-%d %H:%M:%S').timestamp())
                r=result.get(kp)
                if not r or r.get('Статус')!='снято':
                    continue
                if (not Report.same_entry(r,x) or any(r.get(k)!=d.get(k) for k in ('ID IMDb','IMDb','Подробности'))):
                    continue
                old=events.get((f'Повторная сверка · {x.title} · {mid}',f'снято · {mid} · {title}'))
                action=('Снятие в Кинопоиске' if meta.get('from_import') else 'Проверка Кинопоиска')+f' · {x.title} · {mid}'
                if old and not meta.get('rating_cache'):
                    checks[key]=int(datetime.strptime(old,'%Y-%m-%d %H:%M:%S').timestamp())
                elif not any((action,f'{s} · {mid} · {title}') in events for s in ('снято',WAIT_LIBRARY,'ожидает сверки')):
                    continue
                removed[kp]=(path.parent.name,key)
        except (OSError,ValueError,TypeError,KeyError,OverflowError,csv.Error):
            log('Пропускаю неполный отчёт · '+str(path))
    # Не трогаем отметку, которую пользователь вернул после успешной очистки.
    for path in sorted((folder/'watched').glob('*/result.csv')):
        for kp,r in table(path).items():
            if r['Статус']=='снято':
                confirmed.pop(kp,None)
            if kp in removed and path.parent.name>=removed[kp][0] and r['Статус']=='снято':
                del removed[kp]
    items=[]
    index={}
    seed={}
    for kp in unrated:
        if kp in confirmed:
            items.append(unrated[kp])
            index[kp]=(confirmed[kp],'')
            continue
        if kp not in removed:
            continue
        x,mid,title=removed[kp][1]
        items.append(x)
        index[kp]=(mid,title)
        stamp=checks.get((x,mid,title))
        if recent_rating(stamp):
            seed[kp]=(stamp,('к удалению',mid,title))
    return items,index,seed


def live_count(b,source,watched,sleep,*,expected=None,stop=None):
    """Читаем только счётчик раздела. Ни списка карточек, ни переходов по страницам."""
    url=source.url if watched else f'{KP_SITE}/user/{source.owner}/votes/'
    expression=KP_WATCH_COUNT if watched else KP_HISTORY
    nav=ProfileRedirect(source.owner,url,'Оценки и просмотры' if watched else 'История оценок')
    b.cmd('Network.setCacheDisabled',cacheDisabled=True)
    try:
        last=None
        for attempt in range(2 if expected is not None else 1):
            if stop and stop():
                raise KeyboardInterrupt
            if attempt:
                if nav.polls:
                    break
                sleep(1.5)
            b.go(url)
            previous=None
            for _ in range(20):
                if stop and stop():
                    raise KeyboardInterrupt
                current=b.url()
                if 'captcha' in current.lower():
                    raise Halt('Кинопоиск запросил проверку при чтении счётчика.')
                if nav.observe(b,current,print):
                    previous=None
                    sleep(.4)
                    continue
                if current.split('#')[0].rstrip('/')==url.rstrip('/'):
                    count=read_view(b,expression)
                    if isinstance(count,dict):
                        check_kp_response(count)
                        if watched:
                            try:
                                size,viewed=source.read_counts(count,1)
                                count=viewed if size else 0
                            except NotReady:
                                count=None
                    if type(count) is int and count>=0 and b.url()==current:
                        if count==previous:
                            last=count
                            if expected is None or count==expected:
                                return count
                            break
                        previous=count
                        sleep(.4)
                        continue
                previous=None
                sleep(.4)
        if last is None:
            if expected is None and not watched:
                raise Halt('Не читается счётчик «История оценок». Проверь доступ к истории в своём профиле.')
            raise Halt('Не читается счётчик Кинопоиска. Снятие не подтверждено. Проверь отчёт.')
        return last
    finally:
        if not b.closed:
            b.cmd('Network.setCacheDisabled',cacheDisabled=False)


def recover_scores(b,source,rows,uncertain,log,stop,sleep):
    """Читаем историю один раз и уточняем до трёх карточек. Список заново не обходим."""
    if stop():
        raise KeyboardInterrupt
    log(f'Не удалось разобрать отметки на постерах · {len(uncertain)}. Сверяю с «Историей оценок».')
    total=live_count(b,source,False,sleep,stop=stop)
    known={x.kp for x in rows if x.score is not None}
    need=total-len(known)
    log(f'В истории оценок · {total}. На постерах прочитано · {len(known)}.')
    if need==0:
        return rows
    mismatch=f'В истории оценок {total}, прочитано {len(known)}. '
    if need<0 or need>len(uncertain) or need>3:
        raise Halt(mismatch+'Не удалось подтвердить все баллы. Таблица не изменена.')
    targets=uncertain
    if len(targets)>3:
        # Отбираем карточки только при полном совпадении списка ID с числом оценок.
        history=f'{KP_SITE}/user/{source.owner}/votes'
        if b.url().split('#')[0].rstrip('/')!=history:
            raise Halt('Изменился адрес истории оценок. Таблица не изменена.')
        ids=set(read_view(b,KP_HISTORY_IDS))
        if (b.url().split('#')[0].rstrip('/')!=history or len(ids)!=total or
                not known.issubset(ids) or not (ids-known).issubset(uncertain)):
            raise Halt(mismatch+'Не удалось однозначно определить карточки по истории. Таблица не изменена.')
        targets=ids-known
    reader=KinopoiskCardReader(b,source,sleep=sleep,stop=stop)
    recovered={}
    for x in rows:
        if x.kp not in targets:
            continue
        if stop():
            raise KeyboardInterrupt
        log(f'Уточняю оценку на карточке · {len(recovered)+1} из {len(targets)}.')
        reader.open(x)
        try:
            state,button,_=reader.wait(x)
        except Review as exc:
            raise Halt(str(exc)+' Таблица не изменена.') from None
        recovered[x.kp]=int(name(button).rsplit(' ',1)[1]) if state=='present' else None
    result=[replace(x,score=recovered.get(x.kp,x.score)) for x in rows]
    if sum(x.score is not None for x in result)!=total:
        raise Halt(mismatch+'Сверка карточек не подтвердила число оценок. Таблица не изменена.')
    log(f'Число оценок совпало с историей · {total}.')
    return result


def confirm_batch(site,source,watched,report,previous,processed):
    expected=previous-processed
    current=live_count(site.b,source,watched,site.sleep,expected=expected)
    report.log(f'Счётчик Кинопоиска · до {previous}, после {current}. Ожидалось · {expected}.')
    for kp,(state,mid,note) in report.results.items():
        if state==WAIT_LIBRARY:
            report.results[kp]=(('снято',mid,note) if current==expected else
                                ('не подтверждено',mid,'Счётчик Кинопоиска не совпал. Проверь через scan.'))
    report.save()
    return current==expected


def verify_ratings(b,source,home,*,stop=requested_stop,sleep=time.sleep):
    """Старые результаты используются только для сравнения, никогда для записи."""
    scores=rating_snapshot(b,source,print,stop,sleep)
    try:
        library=Library.load(home) if (home/'library.json').is_file() else None
    except Halt:
        library=None
        print('Не удалось сравнить оценки с таблицей. Для обновления введи scan.')
    if library and library.owner==source.owner:
        local={x.kp:x.score for x in library.rows if x.score is not None}
        print(f'Личных оценок на сайте · {len(scores)}. В таблице · {len(local)}.')
        if scores!=local:
            print('Оценки на сайте и в таблице отличаются. Перед очисткой обнови таблицу командой scan.')
    history={}
    results=home/'results'
    for path in sorted(results.glob('*/ratings/cleanup/*/result.csv'),key=lambda p:p.parent.name):
        try:
            meta=json.loads(path.with_name('backup.json').read_text(encoding='utf-8-sig'))
            if (not isinstance(meta,dict) or meta.get('source')!=source.url or meta.get('mode')!='ratings'
                    or not IMDB_OWNER.fullmatch(meta.get('imdb',''))
                    or path.parents[2]!=report_path(home,source,meta['imdb'],True).parent):
                continue
            entries={e['kp']:Entry(**{k:e[k] for k in ('kp','title','year','kind','score')})
                     for e in meta['entries']}
            with path.open(encoding='utf-8-sig',newline='') as f:
                data=list(csv.DictReader(f,delimiter=';',strict=True))
            for d in data:
                x=entries.get(d.get('ID КП'))
                if (x and Report.same_entry(d,x)
                        and d.get('Статус') in ('снято',WAIT_LIBRARY,'ожидает сверки','не подтверждено')):
                    history[x.kp]=x
        except (OSError,ValueError,TypeError,KeyError,csv.Error):
            print('Не удалось прочитать отчёт · '+str(path))
    if not history:
        print('Для этого профиля нет предыдущих попыток снятия в локальных отчётах. Изменений нет.')
        return 0
    missing=len(history.keys()-scores.keys())
    print(f'По всем попыткам снятия · {len(history)} разных карточек. '
          f'Сейчас без оценки {missing}, с оценкой {len(history)-missing}.')
    folder=results/'verification'/datetime.now().strftime('%Y%m%d-%H%M%S-%f')
    folder.mkdir(parents=True,exist_ok=False)
    path=folder/'verification.csv'
    save_table(path,('ID КП','Название','Год','До снятия','Сейчас','Статус','Кинопоиск'),
               [(x.kp,x.title,x.year,x.score,scores.get(x.kp,''),
                 'есть оценка' if x.kp in scores else 'нет оценки',x.url) for x in history.values()])
    print('Сверка без изменений · '+str(path))
    return 0 if missing==len(history) else 2


def cleanup(site,source,items,home,index,cmd,proofs=None,*,stop=requested_stop,ask=input):
    if (not cmd.cleanup or not site.audit or site.mode!=source.mode or cmd.mode!=source.mode
            or not site.owner or len({x.kp for x in items})!=len(items)):
        raise Halt('Неверные данные для очистки.')
    watched=cmd.action=='clear-watched'
    base=report_path(home,source,site.owner,True).parent
    library=site.library
    if library is not None and (library.owner!=source.owner or items!=library.items(cmd)):
        raise Halt('Очередь не совпадает с таблицей Кинопоиска.')
    seed=None
    watch_site=None
    use_counter=source.mode=='ratings'
    if proofs is not None:
        mode=cmd.action.split('-')[1]
        if not proofs:
            print('Нет подтверждённых импортом записей для снятия. Изменений нет. '
                  'Для новой сверки с IMDb добавь --rescan.')
            return 0
        items=[x for x in items if x.kp in proofs]
        if (len(items)!=len(proofs) or any(proofs[x.kp].entry!=x or proofs[x.kp].mode!=mode
                or watched and x.score is not None for x in items)):
            raise Halt('Импорт не совпал с текущей таблицей Кинопоиска.')
        index={k:(p.mid,p.title) for k,p in proofs.items()}
    elif watched:
        total=len(items)
        scored=sum(x.score is not None for x in items)
        overrides=read_matches(home)
        items,index,seed=watched_history(base,source,site.owner,items,overrides)
        if items and not cmd.no_catalog:
            blocked=catalog_conflicts(home,items,{k:v[0] for k,v in index.items()},overrides,print)
            items=[x for x in items if x.kp not in blocked]
            for kp in blocked:
                seed.pop(kp,None)
                index.pop(kp,None)
        direct=sum(x.score is None for x in items)
        print(f'Просмотров в таблице · {total}. С действующим баллом пропущено · {scored}.')
        print(f'Для сверки по Watched · {direct}. По прежнему снятию балла · {len(items)-direct}.')
        if total-scored>len(items):
            print(f'Без подходящего подтверждения или ранее снято · {total-scored-len(items)}. '
                  'Для сверки просмотров без записи введи check-watched. '
                  'Для продолжения переноса введи import-watched.')
        if not items:
            print('Нет подходящих отметок просмотра. Изменений нет.')
            return 0
        if direct:
            watch_site=ImportSite(site.b,'watched',audit=True,sleep=site.sleep)
            watch_site.owner,watch_site.label=site.owner,site.label
            choices=match_records(home)
            for x in items:
                choice=choices.get(x.kp)
                if x.score is None and choice and choice[:4]==(index[x.kp][0],x.title,x.year,x.kind):
                    index[x.kp]=(choice[0],choice[4])
    path=base/('watched' if watched else 'cleanup')/datetime.now().strftime('%Y%m%d-%H%M%S-%f')
    path.mkdir(parents=True,exist_ok=False)
    report=Report(path,items,source.mode,index=index)
    report.path=path/'plan.csv'
    ratings=None
    if proofs is not None:
        report.results={k:('к удалению',p.mid,p.title) for k,p in proofs.items()}
        report.cautions={k:p.warning for k,p in proofs.items()}
    elif source.mode=='ratings':
        ratings=RatingChecks(report,source,site.owner,cmd.rescan,watched_seed=seed)
        report.results={kp:row for kp,(_,row) in ratings.rows.items()}
        report.checked_at={kp:t for kp,(t,_) in ratings.rows.items()}
    elif not cmd.rescan:
        report.results=unfinished_plan(report,source,site.owner,cmd)
    backup=path/'backup.json'
    entries=[dict(vars(x),url=x.url) for x in items]
    if watched:
        for entry in entries:
            entry.update(previous_score=entry['score'],score=None,in_voted_watched=True)
    snapshot=json.dumps(dict(source=source.url,imdb=site.owner,mode=source.mode,action=cmd.action,limit=cmd.limit,
                             rating_cache=ratings is not None,from_import=proofs is not None,
                             entries=entries),ensure_ascii=False,indent=2)
    atom_text(backup,snapshot)
    report.log('Копия исходного списка и отчёты · '+str(path))
    if proofs is not None:
        report.log('План из отчёта импорта. Повторного поиска фильмов в IMDb нет. '
                   'Если с тех пор менял библиотеку IMDb, отмени и добавь --rescan.')
    elif watched:
        report.log('План касается только отметки «Просмотрен». Пустой балл в плане означает сверку '
                   'по Watched, прежний балл — сверку по Your Ratings.')
    report.save()
    if ratings is not None:
        report.log(f'Сверено за последние 24 часа · {len(report.results)} из {len(items)}. '
                   f'Осталось сверить · {len(items)-len(report.results)}. '
                   'Перед снятием проверю профиль и состояние карточки Кинопоиска.')
    elif report.results and proofs is None:
        report.log(f'Восстановлено из незавершённой сверки · {len(report.results)} из {len(items)}. '
                   'Перед снятием проверю каждое совпадение заново.')
    report.log('Составляю план без изменений на сайтах. Для остановки нажми Q.')
    candidates={}
    used={}
    for x in items:
        if x.kp in index:
            used.setdefault(canonical_id(index[x.kp][0]),set()).add(x.kp)
        cached=report.results.get(x.kp)
        if cached and cached[0]=='к удалению':
            used.setdefault(canonical_id(cached[1]),set()).add(x.kp)
    for n,x in enumerate(items,1):
        if cmd.limit and len(candidates)>=cmd.limit:
            break
        cached=report.results.get(x.kp)
        if ratings is not None and x.kp in ratings.rows and not recent_rating(report.checked_at[x.kp]):
            cached=None
        if cached and cached[0]=='пропуск':
            continue
        if not cached:
            if stop():
                report.log('План сохранён. Для продолжения повтори команду без --rescan.')
                return 2
            report.log(f'[{n}/{len(items)}] {x.title} ({x.year})')
            site.mid=''
            if ratings is not None:
                report.checked_at[x.kp]=int(time.time())
        cacheable=True
        try:
            if cached:
                mid,title=cached[1:]
            elif watched and x.score is None:
                mid,title=matching_watch(watch_site,x,index)
            else:
                mid,title=matching_destination(site,x,index)
            ids=used.setdefault(mid,set())
            ids.add(x.kp)
            if len(ids)>1:
                for kp in ids:
                    candidates.pop(kp,None)
                    report.results[kp]=('пропуск',mid,'Несколько карточек КП для одного ID IMDb')
                    if ratings is not None:
                        ratings.rows.pop(kp,None)
            else:
                candidates[x.kp]=(x,mid,title)
                report.results[x.kp]=('к удалению',mid,title)
        except Review as e:
            report.results[x.kp]=('пропуск',watch_site.mid if watched and x.score is None else site.mid,str(e))
            cacheable=not isinstance(e,IncompleteRead)
        except (Halt,BrowserError,OSError,KeyboardInterrupt):
            report.log('Сверка прервана. Для продолжения повтори команду без --rescan. План · '+str(report.path))
            raise
        if not cached:
            if ratings is not None:
                if cacheable:
                    ratings.rows[x.kp]=(report.checked_at[x.kp],report.results[x.kp])
                else:
                    ratings.rows.pop(x.kp,None)
                ratings.save()
            report.save()
            report.log('    '+' · '.join(report.results[x.kp]))
            site.sleep(.65)
    for x in items:
        if x.kp not in candidates and report.results.get(x.kp,('',))[0]!='пропуск':
            report.results[x.kp]=('не проверено','','Достигнут лимит')
    report.save()
    destination=f'{SITE}/user/{site.owner}/watchhistory/' if watched and (proofs is not None or watch_site) else site.destination
    report.log(f'Кинопоиск · {source.url}\nIMDb · {destination}')
    if watch_site and direct<len(items):
        report.log('Прежние оценки · '+site.destination)
    if proofs is not None:
        flagged=sum(bool(proofs[k].warning) for k in candidates)
        if flagged:
            report.log(f'Внимание · ранее были расхождения в названии или годе у {flagged} записей. '
                       'Сверь пары ниже перед подтверждением. Enter отменит очистку.')
    for x,mid,title in candidates.values():
        score=(' · Watched' if x.score is None else f' · ранее {x.score}/10') if watched else (
            f' · {x.score}/10' if x.score else '')
        hint=proofs[x.kp].warning if proofs is not None else ''
        print(f'  {x.title} ({x.year}){score} → {title} · {mid}'+(' · ⚠ '+hint if hint else ''))
    count=len(candidates)
    section='Просмотрен' if watched else SOURCE_NAME[source.mode]
    report.log(f'К снятию в разделе «{section}» — {count} из {len(items)}. План · {report.path}')
    if cmd.dry_run or not candidates:
        report.log('Изменений нет.')
        return 0
    expected=f'{cmd.action} {count}'
    print('Проверь оба профиля и plan.csv. Автоматической отмены нет. IMDb останется без изменений.')
    if use_counter:
        if watched:
            print('Будет снята отметка «Просмотрен». Даты просмотра могут быть утрачены. '
                  'Карточки с оценкой и «Буду смотреть» не меняются.')
        else:
            print('Снимаются только числовые оценки. Фильмы могут остаться в «Оценках и просмотрах».')
    if use_counter or proofs is not None:
        print('Сверь названия и ID в плане. Если ты изменил библиотеку IMDb, '
              f'нажми Enter и запусти {cmd.action} --rescan.')
    if ask(f'Для очистки введи {expected} или нажми Enter для отмены → ').strip()!=expected:
        report.log('Очистка отменена. Изменений нет.')
        return 2
    if backup.read_text(encoding='utf-8-sig')!=snapshot:
        raise Halt('Резервная копия изменилась. Очистка отменена.')
    if proofs is not None:
        if Library.load(home)!=library or confirmed_imports(home,source,site.owner,cmd,library.items(cmd),lambda _:None)!=proofs:
            raise Halt('Таблица или отчёты изменились. Сформируй план заново.')
    elif ratings is None:
        site.verify()
    elif watched:
        site.verify_account()
    cleaner=KinopoiskCleaner(site.b,source,sleep=site.sleep,stop=stop,watched=watched)
    report.path=path/'result.csv'
    report.save()
    processed=0
    try:
        previous=live_count(site.b,source,watched,site.sleep) if use_counter else None
        for n,(x,mid,title) in enumerate(candidates.values(),1):
            if stop():
                if use_counter and any(r[0]==WAIT_LIBRARY for r in report.results.values()):
                    confirm_batch(site,source,watched,report,previous,processed)
                return 2
            step='Снятие в Кинопоиске' if proofs is not None else (
                'Проверка Кинопоиска' if use_counter else 'Повторная сверка')
            report.log(f'[{n}/{count}] {step} · {x.title} · {mid}')
            cleaner.sent=False
            try:
                checked=None
                if proofs is not None:
                    checked=proofs[x.kp]
                    if (checked.mid,checked.title)!=(mid,title):
                        raise Halt('Изменилось соответствие из отчёта импорта.')
                elif ratings is not None:
                    checked=ratings.take(x.kp,mid,title)
                elif matching_destination(site,x,index)!=(mid,title):
                    raise Review('Изменилось соответствие на IMDb.')
                report.results[x.kp]=('не подтверждено',mid,'При прерывании проверь эту запись на Кинопоиске.')
                report.save()
                if not cleaner.remove(x,checked=checked):
                    report.results[x.kp]=('не подтверждено',mid,'После перезагрузки отметка осталась.')
                    report.save()
                    report.log('Снятие не подтвердилось. Повторного нажатия не будет.')
                    return 2
            except Review as e:
                if cleaner.sent:
                    raise Halt('Результат не подтверждён. Повторного нажатия не будет.') from e
                report.results[x.kp]=('пропуск',mid,str(e))
            else:
                processed+=1
                report.results[x.kp]=(WAIT_LIBRARY if use_counter else 'снято',mid,title)
            report.save()
            report.log('    '+' · '.join(report.results[x.kp]))
            site.sleep(.9)
            if use_counter and processed==1 and report.results[x.kp][0]==WAIT_LIBRARY and n<count:
                report.log('Проверяю уменьшение счётчика Кинопоиска после первого снятия.')
                if not confirm_batch(site,source,watched,report,previous,processed):
                    return 2
        if use_counter and any(r[0]==WAIT_LIBRARY for r in report.results.values()):
            if not confirm_batch(site,source,watched,report,previous,processed):
                return 2
    finally:
        removed={kp for kp,row in report.results.items() if row[0]=='снято'}
        if library and removed:
            if Library.load(home)!=library:
                raise Halt('Таблица изменилась во время очистки. Проверь результат и запусти scan.')
            library.removed(cmd.action,removed).save(home)
            report.log(f'Таблица обновлена по подтверждённым снятиям · {len(removed)}.')
        if not use_counter:
            report.log(f'Подтверждено снятие {processed} из {count}. Результаты · {report.path}')
        else:
            statuses=[r[0] for r in report.results.values()]
            uncertain=statuses.count(WAIT_LIBRARY)+statuses.count('не подтверждено')
            report.log(f'По карточкам и счётчику подтверждено {statuses.count("снято")} из {count}. Результаты · {report.path}')
            if uncertain and watched:
                report.log(f'Без подтверждения · {uncertain}. Проверь «Оценки и просмотры» и result.csv. '
                           'Для обновления таблицы введи scan.')
            elif uncertain:
                report.log(f'Без подтверждения · {uncertain}. Введи verify-ratings для сверки без повторного снятия.')
    return 0


def console_pending():
    if os.name=='nt' and sys.stdin.isatty():
        import msvcrt
        return bool(msvcrt.kbhit())
    return False


def login_source(b,expected=None,*,for_scan=False,sleep=time.sleep,pending=console_pending):
    """Проверяем ссылку в шапке или признаки владения открытым профилем."""
    existing={p['targetId'] for p in b.pages() if p['targetId']!=b.target}
    print('\nОткрываю Кинопоиск. Если вход сохранён, продолжу автоматически.',flush=True)
    if for_scan and expected:
        print('Открываю «Оценки и просмотры» сохранённого профиля.',flush=True)
        b.cmd('Network.setCacheDisabled',cacheDisabled=True)
        try:
            b.go(Source(expected,'ratings').url)
        finally:
            if not b.closed:
                b.cmd('Network.setCacheDisabled',cacheDisabled=False)
    else:
        b.go(f'{KP_SITE}/user/{expected}/' if expected else KP_SITE+'/')
    print('Если нужен вход, войди через Яндекс и открой свой профиль через аватар. '
          'Для ручной проверки нажми Enter в консоли.',flush=True)
    while True:
        previous=None
        waiting='Профиль Кинопоиска ещё не определён.'
        for attempt in range(120):
            if pending():
                break
            try:
                owner=discover_source(b,automatic=True,existing=existing)
                if expected and owner!=expected:
                    waiting='Вход выполнен в другой аккаунт. Выбери профиль '+expected+'.'
                    break
                signature=(owner,b.target,b.url())
                if previous==signature:
                    print('Кинопоиск · вход подтверждён, продолжаю.',flush=True)
                    return owner
                previous=signature
            except (Halt,BrowserError) as exc:
                if b.closed or getattr(b,'disconnected',False):
                    raise
                previous=None
                waiting=str(exc)
            if attempt in (7,29,59,89):
                print(f'Ожидаю вход · {waiting} После входа можно нажать Enter в консоли.',flush=True)
            sleep(.5)
        print('Кинопоиск · '+waiting,flush=True)
        prompt('Открой свой профиль. Enter или ready — проверить сейчас, back — выйти → ',('','ready'))
        try:
            owner=discover_source(b,existing=existing)
            if expected and owner!=expected:
                raise Halt('Этот аккаунт не совпадает с таблицей. Открой профиль '+expected+' или введи back.')
            return owner
        except (Halt,BrowserError) as e:
            if b.closed or getattr(b,'disconnected',False):
                raise
            print('Пауза · '+str(e))


def startup_event(home,cmd,stage):
    # Только имя команды и этап. Адреса, имена аккаунтов и страницы не записываем.
    try:
        with (home/'startup.log').open('a',encoding='utf-8') as f:
            f.write(f'{datetime.now():%Y-%m-%d %H:%M:%S}  {cmd.action}  {stage}\n')
    except OSError:
        pass


def empty_selection(cmd,library):
    if cmd.action=='clear-ratings':
        print(f'В таблице числовых оценок · 0. Просмотров · {len(library.watched)}. '
              'Для отметок просмотра используй clear-watched --dry-run. '
              'Если на сайте есть баллы, проверь их командой verify-ratings. Изменений нет.')
    else:
        print('В этой части таблицы нет записей. Для обновления введи scan.')
    return 0


def start_transfer(b,home,cmd):
    if cmd.action=='scan':
        previous=None
        if (home/'library.json').is_file():
            try:
                previous=Library.load(home)
            except Halt:
                previous=None
        startup_event(home,cmd,'Вход в Кинопоиск')
        owner=login_source(b,previous.owner if previous else None,for_scan=True)
        if previous and previous.owner!=owner:
            raise Halt('В этом профиле таблица другого аккаунта. Выбери profile second и повтори scan.')
        startup_event(home,cmd,'Чтение библиотеки')
        scan_library(b,home,owner,reuse_first=previous is not None)
        return 0
    if cmd.action=='verify-ratings':
        return verify_ratings(b,Source(login_source(b),'ratings'),home)
    library=Library.load(home)
    library.describe(home)
    source=Source(library.owner,cmd.mode)
    items=library.items(cmd)
    if not items:
        return empty_selection(cmd,library)
    if cmd.cleanup and not cmd.dry_run:
        startup_event(home,cmd,'Вход в Кинопоиск')
        login_source(b,library.owner)
    print(f'Найдено {len(items)} · фильмов {sum(x.kind==FILM for x in items)}, сериалов {sum(x.kind==SHOW for x in items)}.')
    startup_event(home,cmd,'Вход в IMDb')
    print('\nПроверяю вход в IMDb. Если нужно, войди и выбери язык English.',flush=True)
    if cmd.cleanup:
        print('Очистка Кинопоиска · определяю профиль IMDb для выбора отчёта. Изменений в IMDb не будет.')
    elif cmd.audit:
        print('Проверка без изменений в IMDb.')
    else:
        print('Для записи проверь режим Private у '+DEST_NAME[cmd.mode]+'. Видимость программа не меняет.')
        if cmd.mode=='watched':
            print('В меню IMDb открой Your watch history. Если стоит Public, выбери Private и нажми Save.')
            print('Оставь сортировку Date added, новые сверху. Переносится только отметка просмотра.')
    site=ImportSite(b,cmd.mode,audit=cmd.audit or cmd.cleanup)
    site.fast=cmd.fast
    site.library=library
    if cmd.choose:
        site.choice_home=home
        print('При неоднозначности выбери фильм в рабочей вкладке. На сайтах ничего не нажимай кроме ссылок.')
    while True:
        try:
            if cmd.action=='clear-watched' or (cmd.cleanup and not cmd.rescan and
                    any((home/'results').glob('*/'+cmd.mode+'/import/'+cmd.mode+'.csv'))):
                site.verify_account()
            else:
                site.verify()
            print('IMDb · профиль подтверждён.',flush=True)
            break
        except (Halt,BrowserError) as e:
            if b.closed or getattr(b,'disconnected',False):
                raise
            print('Пауза · '+str(e))
            prompt('После входа в IMDb нажми Enter или введи ready. Для отмены — back → ',('','ready'))
    startup_event(home,cmd,'Аккаунт IMDb подтверждён')
    if cmd.cleanup and not cmd.rescan:
        proofs=confirmed_imports(home,source,site.owner,cmd,items)
        if proofs is not None:
            return cleanup(site,source,items,home,None,cmd,proofs)
        print('Нет полного отчёта импорта этой пары профилей. Использую обычную сверку с IMDb.')
    overrides=read_matches(home)
    index=None
    if (cmd.cleanup or cmd.audit) and cmd.action!='clear-watched':
        index=make_index(home,cmd,items,overrides,{},print,source=source,owner=site.owner)
    if cmd.cleanup:
        return cleanup(site,source,items,home,index,cmd)
    folder=report_path(home,source,site.owner,cmd.audit)
    report=Report(folder,items,cmd.mode,index=index)
    if cmd.audit:
        if not cmd.rescan and report.path.is_file():
            try:
                states={report.existing,'можно добавить','расхождение','проверить'}
                report.results=report.partial(report.path,states) or {}
            except (OSError,ValueError,csv.Error) as e:
                report.log('Не удалось прочитать предыдущую сверку · '+str(e))
            if report.results:
                report.log(f'Восстановлено из незавершённой сверки · {len(report.results)} из {len(items)}.')
    elif not cmd.rescan or cmd.mode=='watched':
        report.restore(overrides,rescan=cmd.rescan)
    if cmd.choose:
        report.results={k:v for k,v in report.results.items() if v[0]!='проверить'}
    print('\nКинопоиск · '+source.url)
    print('IMDb · '+site.destination)
    print('Режим · '+cmd.action+' · осталось '+str(len(items)-len(report.results)))
    print('Отчёт · '+str(report.path))
    if report.waiting():
        print(f'Сохранено для сверки с историей IMDb · {len(report.waiting())}. Повторного нажатия не будет.')
    if len(report.results)==len(items) and not report.waiting():
        report.save()
        report.summary()
        print('Все записи уже обработаны. Повтори с --rescan для новой сверки.')
        return 0
    if not cmd.audit and len(report.results)<len(items):
        prompt('Проверь оба профиля. Введи start для переноса или back для отмены → ',('start',))
        if (cmd.fast or cmd.mode=='watched') and not cmd.rescan:
            preview=report_path(home,source,site.owner,True)/(cmd.mode+'.csv')
            if preview.is_file():
                try:
                    site.preview=report.partial(preview,{report.existing,'можно добавить'},include_complete=True)
                    report.log(f'Из check-{cmd.mode} взято соответствий · {len(site.preview)}. Состояние сверю заново.')
                except (OSError,ValueError,csv.Error):
                    report.log(f'Не удалось прочитать check-{cmd.mode}. Выполню поиск заново.')
        known=report.results.keys()|site.preview.keys() if cmd.fast else report.results
        index=make_index(home,cmd,items,overrides,known,report.log,source=source,owner=site.owner)
    print('Q в консоли остановит обработку между записями. Не меняй аккаунты во время работы.')
    while True:
        try:
            site.verify()
            done=transfer(site,report,index,cmd.limit)
            result='Обработка завершена. ' if done else 'Обработка остановлена. '
            if done and report.waiting():
                result='Остались неподтверждённые просмотры. '
            report.log(result+'Отчёт — '+str(report.path))
            if not cmd.choose and any(v[0]=='проверить' for v in report.results.values()):
                print(f'Если нужный фильм виден по обложке, введи {cmd.action} --choose.')
            return 0 if done else 2
        except (Halt,BrowserError,OSError) as exc:
            if b.closed:
                raise
            try:
                site.diagnostics(folder)
            except (Halt,OSError):
                pass
            print('Пауза · '+str(exc)[:240])
            prompt('После проверки введи resume для продолжения или back для выхода в меню → ',('resume',))
            site.manual_private=False
            report.results={k:v for k,v in report.results.items() if v[0]!='не подтверждено'}


HELP="""
КИНОПОИСК → IMDb    •    Windows    •    6.2.3

  scan               Получить или обновить всю таблицу Кинопоиска
  library            Показать дату, количество записей и путь к CSV без браузера
  catalog            Показать версию справочника и число известных ID без сети
  update-catalog     Обновить справочник из Wikidata без браузера

  import-ratings     Перенести личные оценки
  import-watched     Перенести просмотренные фильмы и сериалы без изменения баллов
  import-watchlist   Перенести «Буду смотреть»
  check-ratings      Сверить оценки без записи
  check-watched      Сверить просмотры с Your watch history без записи
  check-watchlist    Сверить список без записи
  verify-ratings     Сверить результаты снятия по библиотеке Кинопоиска без IMDb и изменений
  clear-ratings      Снять в Кинопоиске оценки, совпадающие с IMDb
  clear-watched      Снять подтверждённые просмотры без балла из отчёта import-watched
  clear-watchlist    Убрать из «Буду смотреть» только записи из IMDb Watchlist

  profile ИМЯ        Выбрать отдельный локальный профиль браузера
  match КП IMDb      Исправить соответствие по ID для следующих запусков
  reports            Показать папку отчётов
  self-test          Проверить браузер без входа
  help               Показать команды
  exit               Закрыть программу

Сначала выполни scan. Повторяй его только для загрузки изменений с Кинопоиска.
Сохранённый вход определю автоматически. Если нужна помощь, подсказка появится в консоли.
Для первой пробы после сканирования введи import-watchlist --limit 1.
Для продолжения прерванной сверки повтори команду с теми же профилями.
--rescan повторит проверку IMDb по сохранённой таблице. --no-catalog отключит Wikidata.
--choose предложит выбрать фильм по обложке, если автоопределение не удалось.
Например, import-ratings --choose. Выбор запоминается. Для удаления этот режим недоступен.
В import-* и check-* поиск следующего фильма идёт в фоне. --standard отключит ускорение.
clear-* используют успешные строки импорта. Если отчёта нет или указан --rescan, выполняется сверка IMDb.
Для просмотра плана без снятия отметок введи clear-watched --dry-run.
Очистка всегда отдельная. Начни с clear-ratings --dry-run или clear-watchlist --dry-run.
Для пробы с одной записью — clear-watchlist --limit 1. Перед снятием потребуется подтверждение.
"""
ACTIONS={'import-ratings','import-watchlist','import-watched','check-ratings','check-watchlist','check-watched','verify-ratings',
         'clear-ratings','clear-watchlist','clear-watched'}


@dataclass(frozen=True)
class Command:
    action: str
    limit: int=0
    rescan: bool=False
    no_catalog: bool=False
    extra: tuple=()
    dry_run: bool=False
    standard: bool=False
    choose: bool=False

    @property
    def fast(self):
        return not self.standard and self.action.startswith(('import-','check-'))

    @property
    def audit(self):
        return self.action.startswith('check-')

    @property
    def cleanup(self):
        return self.action.startswith('clear-')

    @property
    def mode(self):
        if self.action=='clear-watched':
            return 'ratings'
        return self.action.split('-')[-1]


def parse_command(parts):
    if not parts:
        return Command('help')
    action,*args=[v.lower() for v in parts]
    action={'-h':'help','--help':'help','quit':'exit','--self-test':'self-test'}.get(action,action)
    if action=='profile' and len(args)==1 and re.fullmatch('[a-z0-9_-]{1,32}',args[0]):
        return Command(action,extra=tuple(args))
    if action=='match' and len(args)==2:
        return Command(action,extra=tuple(args))
    if action in ('help','exit','reports','self-test','scan','library','catalog','update-catalog') and not args:
        return Command(action)
    if action not in ACTIONS:
        raise Halt('Неизвестная команда или параметры. Введи help.')
    if action=='verify-ratings' and args:
        raise Halt('Команда verify-ratings запускается без параметров.')
    limit=0
    flags=set()
    while args:
        flag=args.pop(0)
        if flag in flags:
            raise Halt('Дублируется параметр '+flag)
        flags.add(flag)
        if flag=='--limit' and action.startswith(('import-','clear-')) and args and re.fullmatch('[1-9][0-9]{0,6}',args[0]):
            limit=int(args.pop(0))
        elif flag in ('--standard','--choose') and action.startswith(('import-','check-')):
            continue
        elif flag not in ('--no-catalog','--rescan') and not (flag=='--dry-run' and action.startswith('clear-')):
            raise Halt('Проверь параметры. Для импорта и очистки доступен --limit с положительным числом.')
    return Command(action,limit,'--rescan' in flags,'--no-catalog' in flags,dry_run='--dry-run' in flags,
                   standard='--standard' in flags,choose='--choose' in flags)


def perform(cmd,home):
    if cmd.action=='help':
        print(HELP)
        return 0
    if cmd.action=='reports':
        print('Отчёты · '+str(home/'results'))
        print('Этапы запуска · '+str(home/'startup.log'))
        print('Диагностика scan · '+str(home/'scan.log'))
        return 0
    if cmd.action=='match':
        set_match(home,*cmd.extra)
        return 0
    if cmd.action=='catalog':
        return catalog_summary(home)
    if cmd.action not in ACTIONS|{'self-test','scan','library','update-catalog'}:
        raise Halt('Для списка команд введи help.')
    if os.name!='nt':
        raise Halt('Для работы с браузером нужна Windows 10 или 11.')
    import msvcrt
    home.mkdir(parents=True,exist_ok=True)
    with (home/'run.lock').open('a+b') as lock:
        try:
            msvcrt.locking(lock.fileno(),msvcrt.LK_NBLCK,1)
        except OSError:
            raise Halt('Этот локальный профиль уже используется другим запуском.') from None
        if cmd.action=='update-catalog':
            public_ids(home,print,force=True)
            return 0
        if cmd.action=='library':
            lib=Library.load(home)
            lib.export(home)
            lib.describe(home)
            return 0
        if cmd.action in ACTIONS and cmd.action!='verify-ratings':
            lib=Library.load(home)
            if not lib.items(cmd):
                lib.describe(home)
                return empty_selection(cmd,lib)
        print(f'{cmd.action} · запускаю браузер и проверяю связь…',flush=True)
        startup_event(home,cmd,'Запуск браузера')
        try:
            with Browser(home/'Browser') as b:
                browser_check(b)
                b.cmd('Emulation.setFocusEmulationEnabled',enabled=False)
                startup_event(home,cmd,'Связь с браузером проверена')
                if cmd.action=='self-test':
                    print('Проверка браузера пройдена. Запросов к кинобиблиотекам не было.')
                    return 0
                result=start_transfer(b,home,cmd)
                startup_event(home,cmd,f'Завершение · код {result}')
                return result
        except (Exception,KeyboardInterrupt) as exc:
            startup_event(home,cmd,'Остановка · '+type(exc).__name__)
            raise


def main(argv=None):
    argv=list(sys.argv[1:] if argv is None else argv)
    userhome=Path(os.environ.get('LOCALAPPDATA') or Path.home())/'KinopoiskIMDb'
    current='default'
    if argv[:1]==['--profile'] and len(argv)>=2:
        current=parse_command(['profile',argv[1]]).extra[0]
        argv=argv[2:]
    interactive=not argv
    if interactive:
        print(HELP)
    while True:
        try:
            cmd=parse_command(input('\n['+current+'] → ').split() if interactive else argv)
            if cmd.action=='exit':
                return 0
            if cmd.action=='profile':
                if not interactive:
                    raise Halt('При запуске из терминала укажи --profile ИМЯ перед командой.')
                current=cmd.extra[0]
                print('Выбран локальный профиль '+current+'. Для возврата введи profile default.')
                continue
            code=perform(cmd,userhome/('profile-'+current))
        except EOFError:
            return 0
        except (Cancelled,KeyboardInterrupt):
            print('\nОстановлено. Подтверждённые записи сохранены.')
            code=2
        except (BrowserError,Halt,OSError,csv.Error,ValueError) as e:
            print('Остановлено · '+str(e)[:250])
            code=1
        if not interactive:
            return code


if __name__=='__main__':
    try:
        raise SystemExit(main())
    except (Halt,IndexError) as exc:
        print('Проверь команду · '+str(exc)[:200])
        raise SystemExit(1)
