from alembic import op

revision = "001"
down_revision = None


def upgrade():
    for table in """
users(id integer primary key check(id=1),name unique,password,session)
series(id integer primary key,user_id references users default 1,tmdb integer,title,original,description,poster,backdrop,genres,score,production,year,status default 'Merkliste',favorite default 0,tracked default 1,archive default 0,rating default 0,notes default '',lastdate,manual default 0,checked,baseline default 0,unique(user_id,tmdb))
seasons(id integer primary key,s references series on delete cascade,n integer,external,air,total,available,known,ever default 0,link,first_seen,novel default 0,unique(s,n))
episodes(id integer primary key,k references seasons on delete cascade,n integer,external,title,english,air,runtime,unique(k,n))
watch_progress(e integer primary key references episodes on delete cascade,seen,changed)
watch_history(id integer primary key,s references series on delete cascade,e references episodes on delete set null,title,played,unique(s,title,played))
watch_providers(region,name,provider,primary key(region,name))
availability_history(id integer primary key,k references seasons on delete cascade,region,providers,available,detected)
notifications(id integer primary key,s references series on delete cascade,kind,message,created,state,attempts default 0)
import_history(id integer primary key,created,amount)
import_mappings(title primary key,s references series on delete cascade)
settings(key primary key,value)
scheduled_jobs(id integer primary key,last,next,progress)
system_logs(id integer primary key,created,message)
""".strip().splitlines():
        op.execute("create table " + table)
    op.execute("insert into scheduled_jobs values(1,null,null,'Bereit')")
