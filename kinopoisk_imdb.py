"""Кинопоиск → IMDb, версия 5. Windows и Python 3.10+. Запусти без параметров для меню."""
from __future__ import annotations

import csv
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
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from urllib.parse import urlsplit, quote, parse_qs, urlencode
from http.client import HTTPException
from urllib.request import Request, urlopen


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
        self.rx = queue.Queue()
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
                            self.rx.put(obj)
        except (OSError, ValueError):
            pass
        finally:
            os.close(self.reader)
            self.rx.put(None)

    def call(self, method, params=None, *, target=False, timeout=16):
        if self.closed:
            raise BrowserError('Связь с браузером закрыта.')
        self.seq += 1
        data = dict(id=self.seq, method=method, params=params or {})
        if target:
            data['sessionId'] = self.session
        payload = json.dumps(data,ensure_ascii=False).encode('utf-8') + b'\0'
        try:
            while payload:
                payload = payload[os.write(self.writer,payload):]
            until = time.monotonic()+timeout
            while True:
                result = self.rx.get(timeout=max(0,until-time.monotonic()))
                if result is None:
                    raise BrokenPipeError()
                if result.get('id') == self.seq:
                    break
        except queue.Empty:
            raise BrowserError('Браузер не ответил вовремя. Этап '+method+'.') from None
        except OSError:
            self.closed = True
            if self.proc and self.proc.poll()==4294930433:
                raise BrowserError('Chrome остановился при запуске службы отчётов о сбоях (Crashpad). Запусти START.bat из распакованной папки в Проводнике.') from None
            raise BrowserError('Chrome закрыл соединение. Закрой отдельное окно импортёра, если оно осталось, и запусти снова.') from None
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

    def activate(self, node, *, space=False):
        # Enter получает только сфокусированная кнопка внутри нашей вкладки.
        # Ни клавиатура пользователя, ни положение мыши в Windows не меняются.
        backend = node['backendDOMNodeId']
        self.cmd('Emulation.setFocusEmulationEnabled',enabled=True)
        self.cmd('DOM.scrollIntoViewIfNeeded',backendNodeId=backend)
        self.cmd('DOM.focus',backendNodeId=backend)
        partial = self.cmd('Accessibility.getPartialAXTree',backendNodeId=backend,fetchRelatives=False)['nodes']
        if not partial or not any(
            x.get('backendDOMNodeId')==backend and x.get('role',{}).get('value')=='button'
            and x.get('name',{}).get('value')==node['name']['value']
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


class DifferentTitle(Halt):
    """IMDb открыл неизвестный идентификатор. Не взаимодействовать с карточкой."""


class Review(RuntimeError):
    """Отдельная карточка пропущена до ручной проверки."""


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
    start=ns.index(headings[0])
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
                    raise Halt('Истекло время ожидания. Этап «'+step+'».') from None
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
        except Halt as e:
            if 'Истекло время' not in str(e):
                raise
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
        except Halt as e:
            if 'Истекло время ожидания' not in str(e):
                raise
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
    return [h?.innerText||'',h?.nextElementSibling?.innerText||''];
})()"""
SEARCH_VIEW=r"""(() => {
    const main=document.querySelector('main')||document;
    const rows=[];
    for (const a of main.querySelectorAll('a[href*="/title/tt"]')){
      const box=a.closest('li');
      if(!box||!a.innerText.trim()||!a.getClientRects().length)continue;
      const first=Array.from(box.querySelectorAll('a[href*="/title/tt"]')).find(x=>x.innerText.trim());
      if(a!==first)continue;
      const meta=box.innerText.trim().slice(a.innerText.trim().length).trim().split(/\n(?:Rate|Mark as watched)/)[0];
      rows.push([a.href,a.innerText.trim(),meta.slice(0,160)]);
    }
    return {rows,empty:/no results|no matches|nothing found|нет результатов/i.test(main.innerText)};
})()"""


SOURCE_PATH={'watchlist':'planned-to-watch','ratings':'voted-watched'}
SOURCE_NAME={'watchlist':'Буду смотреть','ratings':'Оценки и просмотры'}
DEST_NAME={'watchlist':'Watchlist','ratings':'Your Ratings'}
KP_ACCOUNT=r"""(() => {
    const header=document.querySelector('header,[role=banner]');
    const links=Array.from(header?.querySelectorAll('a[href]')||[],a=>a.href);
    const buttons=Array.from(document.querySelectorAll('button'),b=>b.innerText.trim());
    return {links,guest:buttons.includes('Войти'),foreign:buttons.includes('Подписаться'),
      header:!!header,profile:!!document.querySelector('a[href*="/movies/voted-watched/"],a[href*="/movies/planned-to-watch/"]')};
})()"""
KP_VIEW=r"""(() => {
    const main=document.querySelector('main');
    const links=[];
    for (const a of main?.querySelectorAll('a[href]')||[]){
        const poster=a.querySelector('img');
        const parent=a.parentElement;
        const box=poster && parent && parent.querySelectorAll('a[href]').length===1;
        const score=box && parent.querySelector('[class*="_rating__"]');
        const mark=box ? (score||parent).innerText.trim() : null;
        links.push([a.href,a.innerText||'',poster?.alt||'',mark]);
    }
    return {heading:document.querySelector('h1')?.innerText||'',page:document.title,links};
})()"""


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
    if len(header)>1 or (shown and header and shown not in header) or (shown and view.get('foreign')):
        raise Halt('Открыт другой профиль. Выбери свой профиль через аватар.')
    if header:
        return next(iter(header))
    if shown and view.get('header') and view.get('profile'):
        return shown
    raise Halt('Открой свой профиль через аватар Кинопоиска и введи ready ещё раз.')


def discover_source(b):
    pages=[p for p in b.pages() if kp_id(p['url'])]
    if not kp_id(b.url()) and len(pages)==1 and pages[0]['targetId']!=b.target:
        b.attach(pages[0]['targetId'])
    p=urlsplit(b.url())
    if p.scheme!='https' or p.netloc not in ('www.kinopoisk.ru','kinopoisk.ru'):
        raise Halt('Закончи вход и открой свой профиль на www.kinopoisk.ru.')
    return detect_source(b.url(),read_view(b,KP_ACCOUNT))


@dataclass(frozen=True)
class Source:
    owner: str
    mode: str

    def __post_init__(self):
        if not re.fullmatch('[1-9][0-9]{0,14}',self.owner) or self.mode not in SOURCE_PATH:
            raise Halt('Не удалось определить раздел Кинопоиска.')

    @property
    def url(self):
        return f'{KP_SITE}/user/{self.owner}/movies/{SOURCE_PATH[self.mode]}/'

    def page(self,href):
        p=urlsplit(href)
        if kp_id(href)!=self.owner or p.path.rstrip('/')!=urlsplit(self.url).path.rstrip('/'):
            return None
        q=parse_qs(p.query,keep_blank_values=True)
        if any(k not in ('page','utm_source','utm_medium','utm_campaign','from') for k in q):
            return None
        n=q.get('page',['1'])
        return int(n[0]) if len(n)==1 and re.fullmatch('[1-9][0-9]{0,5}',n[0]) else None

    def parse(self,view,page):
        heading=clean(view['heading']).lower()
        if re.search('captcha|робот|проверка безопасности',heading+' '+view['page'],re.I):
            raise Halt('Кинопоиск запрашивает проверку. Пройди её в окне скрипта.')
        valid={'ratings':{'оценки и просмотры','мои оценки','оценки'},
               'watchlist':{'буду смотреть','смотреть позже'}}
        if heading not in valid[self.mode]:
            raise NotReady
        count=None
        cards={}
        more=False
        for href,text,alt,poster_text in view['links']:
            label=clean(text)
            pm=self.page(href)
            m=re.fullmatch(r'Все\s*([0-9][0-9 ]*)\s*(?:фильм\w*|сериал\w*|запис\w*|тайтл\w*)?',label,re.I)
            if m and pm in (1,page):
                count=int(m[1].replace(' ',''))
            if pm==page+1:
                more=True
            match=re.fullmatch(r'https://www\.kinopoisk\.ru/(film|series)/([0-9]{1,10})/?(?:\?.*)?',href)
            if not match:
                continue
            kind=SHOW if match[1]=='series' else FILM
            item=cards.setdefault(match[2],{'kind':kind,'marks':set(),'year':'','title':''})
            if item['kind']!=kind:
                raise Halt('Кинопоиск вернул разные типы для одной записи.')
            fields=[clean(s) for s in text.splitlines() if clean(s)]
            if len(fields)>1:
                item['title']=fields[0]
                year=YEAR_RE.search(fields[1])
                if year:
                    item['year']=year[0]
            elif alt and not item['title']:
                parts=re.match(r'(.+)\.\s+((?:18|19|20)[0-9]{2})(?:\D|$)',clean(alt))
                if parts:
                    item.update(title=parts[1],year=parts[2])
            elif fields and not item['title']:
                item['title']=fields[0]
            # Только число на постере самого фильма. Заголовок, год,
            # средние рейтинги и соседние карточки не являются личным баллом.
            if self.mode=='ratings' and poster_text is not None:
                mark=clean(poster_text)
                if mark and not re.fullmatch(r'(?:10|[1-9])',mark):
                    raise NotReady
                item['marks'].add(int(mark) if mark else None)
        rows=[]
        for ident,d in cards.items():
            if not d['title'] or self.mode=='ratings' and len(d['marks'])!=1:
                raise NotReady
            rows.append(Entry(ident,d['title'],d['year'],d['kind'],next(iter(d['marks']),None)))
        if count is None or count and not rows:
            raise NotReady
        return count,rows,more

    def collect(self,b,log=print,stop=requested_stop,sleep=time.sleep):
        entries={}
        total=None
        for page in range(1,100001):
            if stop():
                raise KeyboardInterrupt
            b.go(self.url+('?page='+str(page) if page>1 else ''))
            last=None
            for attempt in range(50):
                try:
                    if self.page(b.url())!=page:
                        if 'captcha' in b.url().lower():
                            raise Halt('Пройди проверку Кинопоиска в браузере.')
                        raise NotReady
                    result=self.parse(read_view(b,KP_VIEW),page)
                    count,rows,more=result
                    if result!=last or (not count and attempt<6):
                        last=result
                        raise NotReady
                    if any(x.kp in entries for x in rows) or self.page(b.url())!=page:
                        raise NotReady
                    if not more and len(entries)+len(rows)<count and attempt<10:
                        raise NotReady
                    break
                except NotReady:
                    sleep(.45)
            else:
                raise Halt(f'Не удалось полностью прочесть страницу {page}. Проверь вход и «Все» без фильтров.')
            if total is not None and count!=total:
                raise Halt('Состав библиотеки изменился во время чтения. Повтори сбор.')
            total=count
            entries.update({x.kp:x for x in rows})
            log(f'Кинопоиск · страница {page} · {len(entries)} из {count}')
            if len(entries)==total and not more:
                values=list(reversed(entries.values()))
                if self.mode=='ratings':
                    values=[x for x in values if x.score is not None]
                    log(f'Личных оценок {len(values)}. Без оценки пропущено {count-len(values)}.')
                return values
            if len(entries)>=total or not more:
                break
            sleep(.6)
        raise Halt(f'Список неполный ({len(entries)} из {total}). Запись в IMDb не начата.')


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


def decode_ids(raw):
    # Открытый общий справочник Wikidata CC0. При неоднозначности не выбираем первый ID.
    lookup={}
    rows=csv.reader(io.StringIO(raw.decode('utf-8-sig')))
    if next(rows,None)!=['kp','imdb']:
        raise ValueError('Неверные столбцы')
    for pair in rows:
        if len(pair)!=2:
            continue
        kp,mid=pair
        if not re.fullmatch('[0-9]{1,10}',kp) or not TITLE_ID.fullmatch(mid):
            continue
        mid=canonical_id(mid)
        if lookup.setdefault(kp,mid)!=mid:
            lookup[kp]=None
    return {k:v for k,v in lookup.items() if v}


def public_ids(home,log):
    # Одинаковый запрос для всех пользователей. Профиль и состав списка не передаются.
    path=home/'wikidata-film-ids.csv'
    cached={}
    if path.is_file() and path.stat().st_size<=16000000:
        try:
            cached=decode_ids(path.read_bytes())
            if cached and time.time()-path.stat().st_mtime<30*86400:
                return cached
        except (ValueError,csv.Error,OSError):
            pass
    log('Загружаю общий справочник фильмов Wikidata. Личный список в запрос не входит.')
    url='https://query.wikidata.org/sparql?'+urlencode({
        'query':'SELECT ?kp ?imdb WHERE { ?film wdt:P2603 ?kp ; wdt:P345 ?imdb . }',
        'format':'csv'})
    try:
        req=Request(url,headers={'Accept':'text/csv','User-Agent':'KinopoiskIMDbLocal/5.0 (personal desktop movie catalog)'})
        with urlopen(req,timeout=65) as f:
            raw=f.read(16000001)
        if len(raw)>16000000:
            raise ValueError('Слишком большой файл')
        found=decode_ids(raw)
        if len(found)<1000:
            raise ValueError('Неполный ответ')
        tmp=path.with_suffix('.tmp')
        tmp.write_bytes(raw)
        tmp.replace(path)
        return found
    except (OSError,ValueError,csv.Error,HTTPException):
        log('Справочник не обновился. Использую местные данные и поиск IMDb.')
        return cached


def title_key(s):
    return norm(re.sub(r'\s*[‐‑–—]\s*','-',s))


def series_meta(text):
    return bool(SERIES_RE.search(text) or re.match(r'^\d{4}\s*[–—]',text))


def search_matches(rows,x,titles):
    # Сравниваем только точные имена и год. Эпизоды и игры не подходят.
    wanted={title_key(t) for t in titles if t}
    out={}
    localized=set()
    for href,caption,meta in rows:
        mid=TITLE_PATH.fullmatch(imdb_path(href))
        meta=clean(meta)
        if (not mid or NOT_MOVIE.search(meta)
                or not x.year or not meta.startswith(x.year)
                or series_meta(meta)!=(x.kind==SHOW)):
            continue
        ident=canonical_id(mid[1])
        if title_key(caption) in wanted:
            out[ident]=caption
        else:
            localized.add(ident)
    if not out and len(localized)==1:
        # Это лишь кандидат для чтения. Оригинальное название на карточке
        # должно точно совпасть с одним из названий на Кинопоиске.
        return {next(iter(localized)):''}
    return out


def verify_identity(ns,x,names,direct):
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
    originals=[re.split(r':\s*',s,1)[1] for s in header if re.match(r'^(?:original title|оригинальное название)\s*:',s,re.I)]
    meta=re.search(r'\(([^()]*(?:18|19|20)\d{2}[^()]*)\)\s*[-–—]\s*IMDb\s*$',root,re.I)
    description=meta[1] if meta else ' '.join(s for s in header if s not in originals and ':' not in s)
    year=YEAR_RE.search(description)
    if not year:
        raise NotReady
    if NOT_MOVIE.search(description) or series_meta(description)!=(x.kind==SHOW):
        raise Review('Тип на IMDb не совпал с Кинопоиском · '+description[:65])
    same=bool({title_key(t) for t in [title,*originals] if t} & {title_key(t) for t in names if t})
    # Для локализованного названия допускается однозначная связь по ID,
    # но только при точном совпадении года и типа.
    if not same and not (direct and year[0]==x.year):
        raise Review('Не совпало название · '+title[:100])
    if not x.year or abs(int(year[0])-int(x.year))>int(direct and same):
        raise Review('Проверь год выпуска · IMDb '+year[0])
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

    def check_identity(self,before_write=False):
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
        if before_write and not ids and not label:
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
        if self.mode=='ratings':
            self.b.go(f'{SITE}/user/{self.owner}/ratings/')
        self.stage='проверка '+DEST_NAME[self.mode]
        for i in range(40):
            if imdb_owner(self.b.url(),self.mode)==self.owner:
                ns=list(lines(self.b.tree()))
                self.last=ns
                try:
                    check_section(ns,self.mode)
                    self.check_identity()
                    state=privacy(ns)
                    if not self.audit:
                        if state=='public':
                            raise Halt('Список открыт. Выбери Private в '+DEST_NAME[self.mode]+' и сохрани.')
                        if state=='unknown' and not self.manual_private:
                            if i<7:
                                raise NotReady
                            print('IMDb не показал видимость. Проверь настройки '+DEST_NAME[self.mode]+'.')
                            if self.ask('Если стоит Private, закрой настройки и введи private. Иначе введи back. ').strip().lower()!='private':
                                raise Cancelled
                            self.manual_private=True
                            continue
                    if imdb_owner(self.b.url(),self.mode)==self.owner:
                        return self.owner
                except NotReady:
                    pass
            self.sleep(.45)
        raise Halt('Проверь вход, раздел '+DEST_NAME[self.mode]+' и язык English.')

    def process_score(self,x,names,direct,audit):
        if type(x.score)!=int or not 1<=x.score<=10:
            raise Review('Нет допустимой оценки Кинопоиска.')
        url=f'{SITE}/title/{self.mid}/'
        def find(ns):
            if not signed_in(ns):
                raise NotReady
            title=verify_identity(ns,x,names,direct)
            movie=Movie(self.mid,x.score,title)
            return movie,card(ns,movie).rating
        m,actual=self.wait(url,'сверка названия и личной оценки',find,22)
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
        self.b.go(x.url)
        for _ in range(15):
            if self.b.url().split('?')[0].rstrip('/')==x.url.rstrip('/'):
                heading,other=read_view(self.b,KP_ORIGINAL)
                if heading:
                    if not title_key(heading).startswith(title_key(x.title)):
                        return ''
                    text=clean(other.splitlines()[0]) if other else ''
                    return re.sub(r'\s*\d{1,2}\+\s*$','',text) if len(text)<180 else ''
            elif 'captcha' in self.b.url():
                raise Halt('Кинопоиск запросил проверку при поиске названия.')
            self.sleep(.45)
        return ''

    def search(self,x,q,names):
        self.stage='поиск на IMDb'
        self.b.go(SITE+'/find/?'+urlencode({'q':q,'s':'tt'}))
        for i in range(24):
            page=self.b.url()
            if imdb_path(page).rstrip('/')=='/find' and parse_qs(urlsplit(page).query).get('q',[''])[0].casefold()==q.casefold():
                view=read_view(self.b,SEARCH_VIEW)
                if view['rows'] or view['empty']:
                    return search_matches(view['rows'],x,names)
            if i in (4,15):
                guard(list(lines(self.b.tree())))
            self.sleep(.45)
        raise Review('Поиск IMDb не дал читаемых результатов')

    def resolve(self,x,index):
        names=[x.title]
        if not x.year:
            raise Review('На Кинопоиске не указан год')
        if x.kp in index:
            mid,alias=index[x.kp]
            return mid,names+[alias],True
        other=self.original(x)
        if other and title_key(other)!=title_key(x.title):
            names.append(other)
        localized=set()
        for query in reversed(names):
            self.sleep(.55)
            found=self.search(x,query,names)
            if len(found)>1:
                raise Review('Несколько совпадений по названию, типу и году')
            if any(found.values()):
                return next(iter(found)),names,False
            localized.update(found)
        if len(localized)==1:
            return next(iter(localized)),names,False
        raise Review('Нет точного совпадения названия, года и типа в IMDb')

    def inspect(self,x,names,direct,*,confirm=False):
        url=SITE+'/title/'+self.mid+'/'
        self.stage='подтверждение Watchlist' if confirm else 'проверка карточки и Watchlist'
        for i in range(22 if confirm else 28):
            check_page(self.b.url(),url)
            ns=list(lines(self.b.tree()))
            self.last=ns
            guard(ns)
            try:
                if not signed_in(ns):
                    raise NotReady
                title=verify_identity(ns,x,names,direct)
                state,button=primary_action(ns,hero_buttons(self.b))
                check_page(self.b.url(),url)
                if confirm and state!='in':
                    raise NotReady
                return state,button,title
            except NotReady:
                self.sleep(.45)
        if confirm:
            raise Halt('IMDb не подтвердил добавление. Повторно кнопку не нажимаю.')
        if not signed_in(self.last):
            raise Halt('Проверь вход в IMDb и язык English.')
        raise Review('Не удалось определить состояние основной кнопки Watchlist')

    def diagnostics(self,folder):
        labels=['Кинопоиск → IMDb','Этап — '+self.stage,'ID IMDb — '+self.mid]
        for n in self.last:
            s=name(n)
            if role(n)=='button' and (re.fullmatch(r'(?:add to |in |remove from )?watchlist|список просмотра|rate(?: [0-9]+)?',s,re.I) or
                                      s.casefold() in PRIVATE|PUBLIC|MENU):
                row='Кнопка · '+s[:100]
                if row not in labels:
                    labels.append(row)
        atom_text(folder/'diagnostics.txt','\n'.join(labels[:16]))

    def process(self,x,index,audit):
        self.sent=False
        self.mid=''
        self.last=[]
        self.evidence=[]
        if audit!=self.audit or (self.mode=='ratings')!=(x.score is not None):
            raise Halt('Режим обработки не совпал с содержимым источника.')
        self.mid,names,direct=self.resolve(x,index)
        url=SITE+'/title/'+self.mid+'/'
        self.stage='открытие фильма'
        try:
            self.open_page(url)
        except DifferentTitle as e:
            raise Review(str(e)) from None
        if x.score is not None:
            return self.process_score(x,names,direct,audit)
        state,button,title=self.inspect(x,names,direct)
        if state=='in':
            return 'уже в списке',self.mid,title
        if audit:
            return 'можно добавить',self.mid,title
        self.sleep(1.3)
        state,again,title=self.inspect(x,names,direct)
        if state=='in':
            return 'уже в списке',self.mid,title
        if again['backendDOMNodeId']!=button['backendDOMNodeId'] or name(again)!=name(button):
            raise Review('Кнопка изменилась во время загрузки. Ничего не отправлено.')
        check_page(self.b.url(),url)
        if requested_stop():
            raise KeyboardInterrupt
        self.stage='добавление в Watchlist'
        self.check_identity(before_write=True)
        check_page(self.b.url(),url)
        # Асинхронно загруженная кнопка могла смениться за время проверки входа.
        state,final,title=self.inspect(x,names,direct)
        if state=='in':
            return 'уже в списке',self.mid,title
        if final['backendDOMNodeId']!=again['backendDOMNodeId'] or name(final)!=name(again):
            raise Review('Кнопка Watchlist изменилась. Отправка отменена.')
        self.stage='добавление в Watchlist'
        self.sent=True
        self.b.activate(final)
        # После нажатия повторяем только чтение. Вторая активация сняла бы закладку.
        self.sleep(1.6)
        check_page(self.b.url(),url)
        guard(list(lines(self.b.tree())))
        self.open_page(url)
        self.inspect(x,names,direct,confirm=True)
        return 'добавлено',self.mid,title


class Cancelled(Exception):
    """Возврат в меню."""


def report_path(home,source,destination,audit):
    if not IMDB_OWNER.fullmatch(destination):
        raise Halt('Не подтверждён профиль IMDb.')
    key=hashlib.sha256((source.owner+'|'+destination).encode('ascii')).hexdigest()[:24]
    return home/'results'/key/source.mode/('check' if audit else 'import')


class Report:
    def __init__(self,folder,items,mode):
        self.folder=Path(folder)
        self.folder.mkdir(parents=True,exist_ok=True)
        self.path=self.folder/(mode+'.csv')
        self.items=items
        self.results={}
        self.ok={'добавлено','совпадает' if mode=='ratings' else 'уже в списке'}

    def log(self,s):
        print(s,flush=True)
        with (self.folder/'log.txt').open('a',encoding='utf-8') as f:
            f.write(datetime.now().strftime('%Y-%m-%d %H:%M:%S')+'  '+s+'\n')

    def save(self):
        rows=[]
        for x in self.items:
            state,ident,note=self.results.get(x.kp,('в очереди','',''))
            rows.append((x.kp,x.title,x.year,x.kind,x.score or '',ident,state,note,x.url,
                         SITE+'/title/'+ident+'/' if ident else ''))
        save_table(self.path,('ID КП','Название','Год','Тип','Оценка КП','ID IMDb','Статус',
                              'Подробности','Кинопоиск','IMDb'),rows)

    def restore(self,overrides):
        if not self.path.is_file():
            return
        current={x.kp:x for x in self.items}
        with self.path.open(encoding='utf-8-sig',newline='') as f:
            for d in csv.DictReader(f,delimiter=';',strict=True):
                row=current.get(d.get('ID КП'))
                mid=d.get('ID IMDb','')
                if (row and d.get('Статус') in self.ok and TITLE_ID.fullmatch(mid or '')
                        and d.get('Название')==safe(row.title) and d.get('Тип')==row.kind
                        and d.get('Год')==row.year and d.get('Кинопоиск')==row.url
                        and d.get('Оценка КП')==str(row.score or '')
                        and overrides.get(row.kp,mid)==mid and d.get('IMDb')==SITE+'/title/'+mid+'/'):
                    state='совпадает' if row.score else 'уже в списке'
                    self.results[row.kp]=(state,canonical_id(mid),'Подтверждено в прошлом запуске')

    def summary(self):
        states=[x[0] for x in self.results.values()]
        self.log('Добавлено %d. Уже было %d. Можно добавить %d. Расхождения %d. Проверить %d. В очереди %d.' %
                 (states.count('добавлено'),states.count('уже в списке')+states.count('совпадает'),
                  states.count('можно добавить'),states.count('расхождение'),
                  states.count('проверить')+states.count('не подтверждено'),len(self.items)-len(states)))


def transfer(site,report,index,limit=0,stop=requested_stop):
    processed=failed=0
    added=sum(v[0]=='добавлено' for v in report.results.values())
    report.save()
    try:
        for i,x in enumerate(report.items,1):
            if x.kp in report.results:
                continue
            if stop():
                return False
            if limit and added>=limit:
                report.log('Достигнут заданный предел добавлений.')
                break
            if processed and processed%15==0:
                site.verify()
            score=f' · {x.score}/10' if x.score else ''
            report.log(f'[{i}/{len(report.items)}] {x.title} ({x.year}) · {x.kind}{score}')
            try:
                state,mid,note=site.process(x,index,site.audit)
                added+=int(state=='добавлено')
                failed=0
            except Review as e:
                site.diagnostics(report.folder)
                if site.sent:
                    report.results[x.kp]=('не подтверждено',site.mid,str(e))
                    report.save()
                    raise Halt('После нажатия не удалось сверить карточку. Повторная отправка отменена.') from None
                state,mid,note='проверить',site.mid,str(e)
                failed+=1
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
            site.sleep(.9)
        return True
    finally:
        report.summary()


def read_matches(home):
    path=home/'matches.csv'
    if not path.is_file():
        return {}
    with path.open(encoding='utf-8-sig',newline='') as f:
        data={}
        for row in csv.DictReader(f,delimiter=';',strict=True):
            kp,imdb=row.get('kp',''),row.get('imdb','')
            if not re.fullmatch('[1-9][0-9]{0,9}',kp or '') or not TITLE_ID.fullmatch(imdb or ''):
                raise Halt('Проверь локальный файл '+str(path))
            data[kp]=canonical_id(imdb)
        return data


def set_match(home,kp,imdb):
    if not re.fullmatch('[1-9][0-9]{0,9}',kp) or not (imdb=='clear' or TITLE_ID.fullmatch(imdb)):
        raise Halt('Формат команды — match <числовой ID КП> <tt и 7–9 цифр или clear>.')
    matches=read_matches(home)
    if imdb=='clear':
        matches.pop(kp,None)
    else:
        matches[kp]=canonical_id(imdb)
    home.mkdir(parents=True,exist_ok=True)
    save_table(home/'matches.csv',('kp','imdb'),sorted(matches.items()))
    print('Локальные соответствия обновлены. Повтори команду переноса.')


def prompt(message,allowed,ask=input):
    while True:
        value=ask(message).strip().lower()
        if value in {'q','й','quit','back','cancel','exit'}:
            raise Cancelled
        if value in allowed:
            return value
        print('Допустимые команды — '+', '.join(allowed)+', back.')


def start_transfer(b,home,cmd):
    source_name=SOURCE_NAME[cmd.mode]
    b.go(KP_SITE+'/')
    print('\n1. Войди через Яндекс в открытом Chrome. Через аватар открой свой профиль Кинопоиска.')
    print('Нужный раздел программа найдёт сама. Пароли и коды вводи только на сайтах.')
    while True:
        prompt('Введи ready после входа или back для отмены → ',('ready',))
        try:
            source=Source(discover_source(b),cmd.mode)
            print('Источник · '+source.url)
            items=source.collect(b)
            if not items:
                print('В разделе «'+source_name+'» нет записей для переноса. Проверь выбранный профиль.')
                return 0
            break
        except (Halt,BrowserError) as e:
            if b.closed:
                raise
            print('Пауза · '+str(e))
    print(f'Найдено {len(items)} · фильмов {sum(x.kind==FILM for x in items)}, сериалов {sum(x.kind==SHOW for x in items)}.')
    b.go(MY_WL)
    print('\n2. Войди в IMDb в том же окне. Выбери язык English.')
    if cmd.audit:
        print('Проверка без изменений в IMDb.')
    else:
        print('Для записи проверь режим Private у '+DEST_NAME[cmd.mode]+'. Видимость программа не меняет.')
    site=ImportSite(b,cmd.mode,audit=cmd.audit)
    while True:
        prompt('После входа в IMDb введи ready или back для отмены → ',('ready',))
        try:
            site.verify()
            break
        except (Halt,BrowserError) as e:
            if b.closed:
                raise
            print('Пауза · '+str(e))
    folder=report_path(home,source,site.owner,cmd.audit)
    report=Report(folder,items,cmd.mode)
    overrides=read_matches(home)
    if not cmd.audit and not cmd.rescan:
        report.restore(overrides)
    print('\nКинопоиск · '+source.url)
    print(f'IMDb · {SITE}/user/{site.owner}/{cmd.mode}/')
    print('Режим · '+cmd.action+' · осталось '+str(len(items)-len(report.results)))
    print('Отчёт · '+str(report.path))
    if len(report.results)==len(items):
        report.save()
        report.summary()
        print('Все записи подтверждены ранее. Повтори с --rescan для новой сверки.')
        return 0
    if not cmd.audit:
        prompt('Проверь оба профиля. Введи start для переноса или back для отмены → ',('start',))
    index={}
    if not cmd.no_catalog and any(x.kp not in overrides and x.kp not in report.results for x in items):
        index={k:(v,'') for k,v in public_ids(home,report.log).items()}
    index.update({k:(v,'') for k,v in overrides.items()})
    print('Q в консоли остановит обработку между записями. Не меняй аккаунты во время работы.')
    while True:
        try:
            site.verify()
            done=transfer(site,report,index,cmd.limit)
            report.log(('Обработка завершена. ' if done else 'Обработка остановлена. ')+'Отчёт — '+str(report.path))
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
КИНОПОИСК → IMDb    •    Windows    •    5.0

  import-ratings     Перенести личные оценки
  import-watchlist   Перенести «Буду смотреть»
  check-ratings      Сверить оценки без записи
  check-watchlist    Сверить список без записи

  profile ИМЯ        Выбрать отдельный локальный профиль браузера
  match КП IMDb      Исправить соответствие по ID для следующих запусков
  reports            Показать папку отчётов
  self-test          Проверить браузер без входа
  help               Показать команды
  exit               Закрыть программу

Для первой пробы введи import-watchlist --limit 1.
Параметры переноса и сверки — --rescan и --no-catalog.
"""
ACTIONS={'import-ratings','import-watchlist','check-ratings','check-watchlist'}


@dataclass(frozen=True)
class Command:
    action: str
    limit: int=0
    rescan: bool=False
    no_catalog: bool=False
    extra: tuple=()

    @property
    def audit(self):
        return self.action.startswith('check-')

    @property
    def mode(self):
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
    if action in ('help','exit','reports','self-test') and not args:
        return Command(action)
    if action not in ACTIONS:
        raise Halt('Неизвестная команда или параметры. Введи help.')
    limit=0
    flags=set()
    while args:
        flag=args.pop(0)
        if flag in flags:
            raise Halt('Дублируется параметр '+flag)
        flags.add(flag)
        if flag=='--limit' and action.startswith('import-') and args and re.fullmatch('[1-9][0-9]{0,6}',args[0]):
            limit=int(args.pop(0))
        elif flag not in ('--rescan','--no-catalog'):
            raise Halt('Проверь параметры. Для переноса доступен --limit с положительным числом.')
    return Command(action,limit,'--rescan' in flags,'--no-catalog' in flags)


def perform(cmd,home):
    if cmd.action=='help':
        print(HELP)
        return 0
    if cmd.action=='reports':
        print('Отчёты · '+str(home/'results'))
        return 0
    if cmd.action=='match':
        set_match(home,*cmd.extra)
        return 0
    if cmd.action not in ACTIONS|{'self-test'}:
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
        with Browser(home/'Browser') as b:
            browser_check(b)
            b.cmd('Emulation.setFocusEmulationEnabled',enabled=False)
            if cmd.action=='self-test':
                print('Проверка браузера пройдена. Запросов к кинобиблиотекам не было.')
                return 0
            return start_transfer(b,home,cmd)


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
