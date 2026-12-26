-- Frozen copy of schema version 1, for migration tests. Do not edit.
create table files(
    id integer primary key,
    path text not null unique,
    project text not null,
    session_id text not null,
    is_sidechain integer not null default 0,
    offset integer not null default 0,
    inode integer not null default 0,
    head_hash text not null default '',
    title text
);
create table events(
    id integer primary key,
    file_id integer not null references files(id),
    offset integer not null,
    uuid text not null,
    parent_uuid text,
    message_id text,
    role text not null,
    timestamp text,
    cwd text,
    git_branch text,
    is_sidechain integer not null,
    is_meta integer not null,
    tool_name text,
    is_tool_result integer not null default 0,
    text text not null,
    unique(file_id, uuid)
);
create table own_tool_calls(tool_use_id text primary key);
create index events_file_offset on events(file_id, offset);
create index events_uuid on events(uuid);
create virtual table events_fts using fts5(
    text, content='events', content_rowid='id',
    tokenize="unicode61 tokenchars '_'"
);
create trigger events_ai after insert on events begin
    insert into events_fts(rowid, text) values (new.id, new.text);
end;
create trigger events_ad after delete on events begin
    insert into events_fts(events_fts, rowid, text) values ('delete', old.id, old.text);
end;
pragma user_version=1;
