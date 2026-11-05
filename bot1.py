import asyncio
import html
import logging
import os
import sqlite3
from dataclasses import dataclass, field

from aiogram import Bot, Dispatcher, F, Router
from aiogram.filters import Command, CommandStart
from aiogram.types import CallbackQuery, ChatMemberUpdated, InlineKeyboardButton, InlineKeyboardMarkup, Message

TOKEN = os.getenv("BOT_TOKEN")
DB_FILE = os.getenv('DB_FILE', 'mentions.sqlite3')
PAGE_SIZE = 8
router = Router()

# Session data is temporary; named groups and participants are kept in SQLite.
@dataclass
class Session:
    owner: int
    mode: str  # select | create | edit
    selected: set[int] = field(default_factory=set)
    page: int = 0
    group_name: str = ''
    group_id: int = 0

sessions: dict[tuple[int, int], Session] = {}
pending_names: set[tuple[int, int]] = set()


def db():
    con = sqlite3.connect(DB_FILE)
    con.row_factory = sqlite3.Row
    return con


def setup_db():
    with db() as con:
        con.executescript('''
        CREATE TABLE IF NOT EXISTS members (
          chat_id INTEGER NOT NULL, user_id INTEGER NOT NULL,
          name TEXT NOT NULL, active INTEGER NOT NULL DEFAULT 1,
          PRIMARY KEY (chat_id, user_id));
        CREATE TABLE IF NOT EXISTS tag_groups (
          id INTEGER PRIMARY KEY AUTOINCREMENT, chat_id INTEGER NOT NULL,
          name TEXT NOT NULL, UNIQUE(chat_id, name));
        CREATE TABLE IF NOT EXISTS group_members (
          group_id INTEGER NOT NULL, user_id INTEGER NOT NULL,
          PRIMARY KEY(group_id, user_id),
          FOREIGN KEY(group_id) REFERENCES tag_groups(id) ON DELETE CASCADE);
        ''')


def enroll(chat_id: int, user):
    if user.is_bot:
        return
    name = (user.full_name or user.username or str(user.id))[:80]
    with db() as con:
        # Respect explicit /leave: only /join reactivates.
        con.execute('''INSERT INTO members(chat_id,user_id,name,active) VALUES (?,?,?,1)
                       ON CONFLICT(chat_id,user_id) DO UPDATE SET name=excluded.name''',
                    (chat_id, user.id, name))


def set_active(chat_id, user_id, active):
    with db() as con:
        con.execute('UPDATE members SET active=? WHERE chat_id=? AND user_id=?',
                    (int(active), chat_id, user_id))


def members(chat_id):
    with db() as con:
        return con.execute('SELECT user_id,name FROM members WHERE chat_id=? AND active=1 ORDER BY name COLLATE NOCASE', (chat_id,)).fetchall()


def groups(chat_id):
    with db() as con:
        return con.execute('SELECT id,name FROM tag_groups WHERE chat_id=? ORDER BY name COLLATE NOCASE', (chat_id,)).fetchall()


def group_users(chat_id, group_id):
    with db() as con:
        return con.execute('''SELECT m.user_id,m.name FROM group_members gm
            JOIN tag_groups g ON g.id=gm.group_id
            JOIN members m ON m.user_id=gm.user_id AND m.chat_id=g.chat_id
            WHERE g.chat_id=? AND g.id=? AND m.active=1 ORDER BY m.name''',
            (chat_id, group_id)).fetchall()


def save_group(chat_id, name, ids):
    with db() as con:
        # Keep names unique within each chat.
        cur = con.execute('INSERT INTO tag_groups(chat_id,name) VALUES (?,?)', (chat_id,name))
        con.executemany('INSERT INTO group_members(group_id,user_id) VALUES (?,?)',
                        [(cur.lastrowid, uid) for uid in ids])


def update_group(chat_id, group_id, ids):
    with db() as con:
        exists = con.execute('SELECT 1 FROM tag_groups WHERE chat_id=? AND id=?',
                             (chat_id, group_id)).fetchone()
        if not exists:
            return False
        con.execute('DELETE FROM group_members WHERE group_id=?', (group_id,))
        con.executemany('INSERT INTO group_members(group_id,user_id) VALUES (?,?)',
                        [(group_id, uid) for uid in ids])
        return True


def delete_group(chat_id, group_id):
    with db() as con:
        con.execute('DELETE FROM group_members WHERE group_id IN (SELECT id FROM tag_groups WHERE chat_id=? AND id=?)', (chat_id,group_id))
        con.execute('DELETE FROM tag_groups WHERE chat_id=? AND id=?', (chat_id,group_id))


def kb(rows):
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text=text, callback_data=data) for text,data in row]
        for row in rows])


def main_keyboard(chat_id):
    rows = [[('📣 Упомянуть всех', 'all')], [('✅ Выбрать нескольких', 'select')],
            [('➕ Создать группу', 'new')]]
    for g in groups(chat_id):
        rows.append([(f'👥 {g["name"]}', f'group:{g["id"]}'),
                     ('✏️', f'edit:{g["id"]}'), ('🗑', f'delete:{g["id"]}')])
    return kb(rows)


def chooser_keyboard(chat_id, s: Session):
    people = members(chat_id)
    total_pages = max(1, (len(people) + PAGE_SIZE - 1) // PAGE_SIZE)
    s.page = max(0, min(s.page, total_pages - 1))
    rows = []
    for p in people[s.page*PAGE_SIZE:(s.page+1)*PAGE_SIZE]:
        mark = '✅' if p['user_id'] in s.selected else '▫️'
        rows.append([(f'{mark} {p["name"][:32]}', f'toggle:{p["user_id"]}')])
    nav = []
    if s.page > 0: nav.append(('◀️', f'page:{s.page-1}'))
    nav.append((f'{s.page+1}/{total_pages}', 'noop'))
    if s.page + 1 < total_pages: nav.append(('▶️', f'page:{s.page+1}'))
    rows.append(nav)
    rows.append([('💾 Сохранить группу' if s.mode in ('create', 'edit') else '📣 Упомянуть выбранных', 'finish')])
    rows.append([('❌ Отмена', 'back')])
    return kb(rows)


async def is_admin(bot: Bot, chat_id: int, user_id: int):
    cm = await bot.get_chat_member(chat_id, user_id)
    return cm.status in ('administrator', 'creator')


async def send_mentions(bot: Bot, chat_id: int, people):
    if not people:
        await bot.send_message(chat_id, 'Некого упоминать. Пусть участники напишут сообщение или /join.')
        return
    # Batches limit both notification flooding and Telegram message length.
    chunks = []
    chunk = []
    for p in people:
        item = f'<a href="tg://user?id={p["user_id"]}">{html.escape(p["name"])}</a>'
        if len(' '.join(chunk + [item])) > 3500 or len(chunk) >= 20:
            chunks.append(' '.join(chunk))
            chunk = []
        chunk.append(item)
    if chunk: chunks.append(' '.join(chunk))
    for i, part in enumerate(chunks):
        await bot.send_message(chat_id, '📣 ' + part, parse_mode='HTML')
        if i + 1 < len(chunks):
            await asyncio.sleep(1)


@router.message(CommandStart())
async def start(message: Message):
    if message.chat.type == 'private':
        await message.answer('Добавь меня в группу и введи там /panel. Участники могут зарегистрироваться командой /join.')
    else:
        enroll(message.chat.id, message.from_user)
        await message.answer('Открой /panel для управления упоминаниями.')


@router.message(Command('join'))
async def join(message: Message):
    if message.chat.type == 'private': return
    enroll(message.chat.id, message.from_user)
    with db() as con:
        con.execute('UPDATE members SET active=1 WHERE chat_id=? AND user_id=?', (message.chat.id,message.from_user.id))
    await message.reply('Ты добавлен(а) в список упоминаний ✅')


@router.message(Command('leave'))
async def leave(message: Message):
    if message.chat.type == 'private': return
    enroll(message.chat.id, message.from_user)
    set_active(message.chat.id, message.from_user.id, False)
    await message.reply('Ты исключён(а) из упоминаний. Вернуться: /join')


@router.message(Command('panel'))
async def panel(message: Message, bot: Bot):
    if message.chat.type == 'private':
        await message.answer('Команда доступна в групповом чате.')
        return
    enroll(message.chat.id, message.from_user)
    await message.answer(f'Панель упоминаний · участников в списке: {len(members(message.chat.id))}',
                         reply_markup=main_keyboard(message.chat.id))


@router.message(Command('all'))
async def mention_all(message: Message, bot: Bot):
    """Mention every active participant registered in this chat."""
    if message.chat.type not in ('group', 'supergroup'):
        await message.answer('Команда /all доступна только в групповом чате.')
        return
    if message.from_user:
        enroll(message.chat.id, message.from_user)
    await send_mentions(bot, message.chat.id, members(message.chat.id))


@router.message(Command('tag'))
async def mention_named_group(message: Message, bot: Bot):
    """Mention a saved group by its name, including names with spaces."""
    if message.chat.type not in ('group', 'supergroup'):
        await message.answer('Команда /tag доступна только в групповом чате.')
        return
    if message.from_user:
        enroll(message.chat.id, message.from_user)
    parts = (message.text or '').split(maxsplit=1)
    if len(parts) < 2 or not parts[1].strip():
        await message.answer('Укажи название: /tag Разработчики. Список: /groups')
        return
    requested = parts[1].strip().casefold()
    group = next((g for g in groups(message.chat.id)
                  if g['name'].casefold() == requested), None)
    if group is None:
        await message.answer('Группа не найдена. Посмотреть названия: /groups')
        return
    await send_mentions(bot, message.chat.id, group_users(message.chat.id, group['id']))


@router.message(Command('groups'))
async def list_named_groups(message: Message):
    if message.chat.type not in ('group', 'supergroup'):
        await message.answer('Команда /groups доступна только в групповом чате.')
        return
    saved = groups(message.chat.id)
    if not saved:
        await message.answer('Сохранённых групп пока нет. Администратор может создать их через /panel.')
        return
    await message.answer('Группы для /tag:\n' + '\n'.join('• ' + g['name'] for g in saved))


@router.callback_query()
async def callback(call: CallbackQuery, bot: Bot):
    if not call.message or not call.data:
        await call.answer()
        return
    chat_id = call.message.chat.id
    if call.message.chat.type == 'private':
        await call.answer('Только для групповых чатов.', show_alert=True)
        return
    if data := call.data:
        if data == 'new' or data.startswith(('delete:', 'edit:')):
            if not await is_admin(bot, chat_id, call.from_user.id):
                await call.answer('Создавать и изменять группы могут только администраторы.', show_alert=True)
                return
    key = (chat_id, call.message.message_id)
    data = call.data
    if data == 'noop':
        await call.answer()
        return
    if data == 'all':
        await call.answer('Отправляю упоминания')
        await send_mentions(bot, chat_id, members(chat_id))
        return
    if data.startswith('group:'):
        await call.answer('Отправляю упоминания')
        await send_mentions(bot, chat_id, group_users(chat_id, int(data.split(':')[1])))
        return
    if data.startswith('edit:'):
        group_id = int(data.split(':')[1])
        group = next((g for g in groups(chat_id) if g['id'] == group_id), None)
        if group is None:
            await call.answer('Группа больше не существует.', show_alert=True)
            return
        s = Session(owner=call.from_user.id, mode='edit', group_name=group['name'],
                    group_id=group_id, selected={p['user_id'] for p in group_users(chat_id, group_id)})
        sessions[key] = s
        await call.answer()
        await call.message.edit_text(f'Изменение группы «{html.escape(s.group_name)}»\nВыбрано: {len(s.selected)}',
                                     reply_markup=chooser_keyboard(chat_id, s), parse_mode='HTML')
        return
    if data.startswith('delete:'):
        delete_group(chat_id, int(data.split(':')[1]))
        await call.answer('Группа удалена')
        await call.message.edit_text('Панель упоминаний', reply_markup=main_keyboard(chat_id))
        return
    if data == 'new':
        pending_names.add((chat_id, call.from_user.id))
        await call.answer()
        await call.message.answer('Напиши название новой группы обычным сообщением (до 40 символов). Отмена: /cancel')
        return
    if data == 'select':
        sessions[key] = Session(owner=call.from_user.id, mode='select')
    elif data == 'back':
        s = sessions.get(key)
        if s and s.owner != call.from_user.id:
            await call.answer('Это меню другого администратора.', show_alert=True)
            return
        sessions.pop(key, None)
        await call.answer()
        await call.message.edit_text('Панель упоминаний', reply_markup=main_keyboard(chat_id))
        return
    elif data.startswith(('toggle:', 'page:')) or data == 'finish':
        s = sessions.get(key)
        if not s or s.owner != call.from_user.id:
            await call.answer('Открой свою панель: /panel', show_alert=True)
            return
        if data.startswith('toggle:'):
            uid = int(data.split(':')[1])
            if uid in s.selected: s.selected.remove(uid)
            else: s.selected.add(uid)
        elif data.startswith('page:'):
            s.page = int(data.split(':')[1])
        else:
            if not s.selected and s.mode != 'edit':
                await call.answer('Сначала выбери участников.', show_alert=True)
                return
            if s.mode in ('create', 'edit') and not await is_admin(bot, chat_id, call.from_user.id):
                await call.answer('Только администратор может сохранять группы.', show_alert=True)
                return
            ids = s.selected.copy()
            if s.mode == 'create':
                try:
                    save_group(chat_id, s.group_name, ids)
                except sqlite3.IntegrityError:
                    await call.answer('Группа с таким названием уже существует.', show_alert=True)
                    return
                await call.answer('Группа создана ✅')
            elif s.mode == 'edit':
                if not update_group(chat_id, s.group_id, ids):
                    await call.answer('Группа больше не существует.', show_alert=True)
                    return
                await call.answer('Состав группы изменён ✅')
            else:
                await call.answer('Отправляю упоминания')
                people = [p for p in members(chat_id) if p['user_id'] in ids]
                await send_mentions(bot, chat_id, people)
            sessions.pop(key, None)
            await call.message.edit_text('Панель упоминаний', reply_markup=main_keyboard(chat_id))
            return
    else:
        await call.answer('Неизвестная команда')
        return
    s = sessions[key]
    await call.answer()
    title = (f'Создание группы «{html.escape(s.group_name)}»' if s.mode == 'create'
             else f'Изменение группы «{html.escape(s.group_name)}»' if s.mode == 'edit'
             else 'Выбери участников')
    await call.message.edit_text(f'{title}\nВыбрано: {len(s.selected)}',
                                 reply_markup=chooser_keyboard(chat_id, s))


@router.message(Command('cancel'))
async def cancel(message: Message):
    pending_names.discard((message.chat.id, message.from_user.id))
    await message.reply('Создание отменено.')


@router.message(F.chat.type.in_({'group', 'supergroup'}))
async def track_messages(message: Message, bot: Bot):
    if not message.from_user:
        return
    enroll(message.chat.id, message.from_user)
    key = (message.chat.id, message.from_user.id)
    if key not in pending_names:
        return
    if not await is_admin(bot, message.chat.id, message.from_user.id):
        pending_names.discard(key)
        return
    name = (message.text or '').strip()
    if not 1 <= len(name) <= 40 or name.startswith('/'):
        await message.reply('Название должно содержать от 1 до 40 символов. Попробуй ещё раз.')
        return
    if any(g['name'].casefold() == name.casefold() for g in groups(message.chat.id)):
        await message.reply('Такое название уже занято. Введи другое.')
        return
    pending_names.discard(key)
    sent = await message.answer(f'Создание группы «{html.escape(name)}»', parse_mode='HTML')
    session = Session(owner=message.from_user.id, mode='create', group_name=name)
    sessions[(message.chat.id, sent.message_id)] = session
    await sent.edit_text(f'Создание группы «{html.escape(name)}»\nВыбрано: 0',
                         reply_markup=chooser_keyboard(message.chat.id, session), parse_mode='HTML')


@router.chat_member()
async def on_member_change(event: ChatMemberUpdated):
    if event.new_chat_member.status in ('left', 'kicked'):
        set_active(event.chat.id, event.new_chat_member.user.id, False)
    elif event.new_chat_member.status in ('member', 'administrator', 'creator'):
        enroll(event.chat.id, event.new_chat_member.user)
        set_active(event.chat.id, event.new_chat_member.user.id, True)


async def main():
    if not TOKEN:
        raise RuntimeError('Set BOT_TOKEN environment variable')
    setup_db()
    logging.basicConfig(level=logging.INFO)
    bot = Bot(TOKEN)
    dp = Dispatcher()
    dp.include_router(router)
    await dp.start_polling(bot, allowed_updates=['message', 'callback_query', 'chat_member'])


if __name__ == '__main__':
    asyncio.run(main())
