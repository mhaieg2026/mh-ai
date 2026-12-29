-- MH AI — مخطط قاعدة البيانات (المرجع) — المرحلة ١
--
-- ⚠️ المصدر النهائي للحقيقة هو `backend/app/models.py` (SQLAlchemy). الملف ده
-- مرجع مقروء للأعمدة والقيود، ولازم يتطابق مع الموديلز عمود بعمود.
--
-- اللهجة: PostgreSQL (ده اللي بيشتغل على السيرفر الحيّ).
-- التطوير والاختبارات المحلية: SQLite عبر `Base.metadata.create_all` — من غير
-- أي PRAGMA أو افتراض SQLite برّه `get_engine()`.
--
-- ليه مش SQLite على السيرفر: Render Free مالوش ديسك دائم (الديسك للخطط المدفوعة
-- بس)، والملفات بتتمسح مع كل نشر ومع كل سكون ١٥ دقيقة. Render Free Postgres
-- موجود بس بينتهي بعد ٣٠ يوم. الاختيار: Postgres مجاني خارجي (Neon) عبر
-- DATABASE_URL.

-- ١) المستخدمون
CREATE TABLE IF NOT EXISTS users (
  id            TEXT NOT NULL PRIMARY KEY,
  email         TEXT UNIQUE,
  phone         TEXT UNIQUE,
  name          TEXT,
  locale        TEXT NOT NULL DEFAULT 'ar-EG',
  plan          TEXT NOT NULL DEFAULT 'free',   -- free | plus | pro | business
  status        TEXT NOT NULL DEFAULT 'active', -- active | suspended | deleted
  password_hash TEXT,                           -- للحسابات اللي بتدخل بكلمة سر (اختياري)
  role          TEXT NOT NULL DEFAULT 'user',   -- user | admin
  last_login_at BIGINT,
  created_at    BIGINT NOT NULL,
  updated_at    BIGINT NOT NULL
);

-- ٢) الجلسات (توكن مجزّأ، مش التوكن نفسه)
CREATE TABLE IF NOT EXISTS sessions (
  id            TEXT NOT NULL PRIMARY KEY,
  user_id       TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
  token_hash    TEXT NOT NULL UNIQUE,
  device        TEXT,
  created_at    BIGINT NOT NULL,
  last_seen_at  BIGINT NOT NULL,
  expires_at    BIGINT NOT NULL,
  revoked_at    BIGINT
);
CREATE INDEX IF NOT EXISTS idx_sessions_user ON sessions(user_id, expires_at);

-- ٣) المحادثات
CREATE TABLE IF NOT EXISTS conversations (
  id            TEXT NOT NULL PRIMARY KEY,
  user_id       TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
  title         TEXT,
  persona       TEXT,                           -- شخصية الرد (app/personas.py)، NULL = الافتراضية
  created_at    BIGINT NOT NULL,
  updated_at    BIGINT NOT NULL,
  archived_at   BIGINT
);
CREATE INDEX IF NOT EXISTS idx_conv_user ON conversations(user_id, updated_at DESC);

-- ٤) الرسائل
CREATE TABLE IF NOT EXISTS messages (
  id              TEXT NOT NULL PRIMARY KEY,
  conversation_id TEXT NOT NULL REFERENCES conversations(id) ON DELETE CASCADE,
  role            TEXT NOT NULL,               -- user | assistant | tool | system
  content         TEXT NOT NULL,
  content_bytes   INTEGER NOT NULL DEFAULT 0,  -- حجم المخرَج بالبايت، لحد أقصى للمخرجات
  provider        TEXT,
  model           TEXT,
  tokens_in       INTEGER,
  tokens_out      INTEGER,
  meta            JSONB,                       -- مصادر، أدوات استُخدمت
  created_at      BIGINT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_msg_conv ON messages(conversation_id, created_at);

-- ٤.٥) المخرجات اللي الشات بيعملها: صورة، صوت، فيديو قصير
-- البيانات نفسها (data) بتتخزن في الصف نفسه: Render Free مالوش ديسك دائم،
-- وأي ملف على الديسك بيتمسح مع كل نشر ومع كل سكون. الفيديو استثناء: بيتعمل
-- رندر على GitHub Actions والصف بيحفظ لينك الملف (source_url) ويفضل
-- status = 'rendering' لحد ما الفيديو يخلص.
CREATE TABLE IF NOT EXISTS artifacts (
  id              TEXT NOT NULL PRIMARY KEY,
  user_id         TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
  conversation_id TEXT REFERENCES conversations(id) ON DELETE SET NULL,
  kind            TEXT NOT NULL,                  -- image | audio | video | document
  mime            TEXT NOT NULL,
  filename        TEXT NOT NULL,
  byte_size       INTEGER NOT NULL DEFAULT 0,
  provider        TEXT,
  status          TEXT NOT NULL DEFAULT 'ready',  -- ready | rendering | failed
  source_url      TEXT,
  data            BYTEA,
  meta            JSONB,
  created_at      BIGINT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_artifact_conv ON artifacts(conversation_id, created_at);
CREATE INDEX IF NOT EXISTS idx_artifact_user ON artifacts(user_id, created_at DESC);

-- ٥) المهام
-- lease_owner/lease_expires_at: قفل عامل واحد بس (بيمنع عاملين ينفذوا نفس المهمة،
--   وبيخلي المهمة اليتيمة (عامل مات) تتحرر لوحدها بعد انتهاء الـlease).
-- version: تحكم تفاؤلي (UPDATE ... WHERE version = ?) عشان تعديلين متزامنين
--   ما يدوسوش على بعض.
-- llm_calls_used: عدّاد نداءات الموديل **لكل مهمة** (مش لكل مستخدم) — حد ٨ خطوات.
CREATE TABLE IF NOT EXISTS tasks (
  id                TEXT NOT NULL PRIMARY KEY,
  user_id           TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
  conversation_id   TEXT REFERENCES conversations(id) ON DELETE SET NULL,
  goal              TEXT NOT NULL,
  title             TEXT,
  status            TEXT NOT NULL DEFAULT 'queued',
                    -- queued | planning | running | waiting_approval | done | failed | canceled
                    -- queued = مستنية عامل ياخدها (الطابور نفسه في نفس الجدول)
  result            TEXT,
  error             TEXT,
  steps_used        INTEGER NOT NULL DEFAULT 0,
  llm_calls_used    INTEGER NOT NULL DEFAULT 0,
  version           INTEGER NOT NULL DEFAULT 1,
  lease_owner       TEXT,
  lease_expires_at  BIGINT,
  attempts          INTEGER NOT NULL DEFAULT 0, -- كام مرة عامل شالها (لإعادة المحاولة بعد وقوع)
  queued_at         BIGINT,
  seen_at           BIGINT,                     -- آخر مرة المستخدم شاف النتيجة (شارة «جديد»)
  result_message_id TEXT,                       -- رسالة النتيجة في المحادثة، مرة واحدة بس
  created_at        BIGINT NOT NULL,
  updated_at        BIGINT NOT NULL,
  finished_at       BIGINT
);
CREATE INDEX IF NOT EXISTS idx_tasks_user ON tasks(user_id, created_at DESC);
CREATE INDEX IF NOT EXISTS idx_tasks_open ON tasks(status) WHERE status IN ('queued','planning','running','waiting_approval');
CREATE INDEX IF NOT EXISTS idx_tasks_lease ON tasks(lease_expires_at) WHERE lease_owner IS NOT NULL;

-- ٦) خطوات المهمة
-- args_hash: بصمة SHA-256 للمعاملات — بتكشف الخطوة المكررة بنفس المدخلات.
-- idempotency_key: مفتاح فريد لكل خطوة داخل المهمة، فإعادة تشغيل نفس الخطوة
--   (بعد crash) ما بتنفذهاش مرتين.
-- consumed_at: امتى اتنفذت الخطوة فعلًا (بيسيب أثر لو اتلغت بعد التنفيذ).
CREATE TABLE IF NOT EXISTS task_steps (
  id               TEXT NOT NULL PRIMARY KEY,
  task_id          TEXT NOT NULL REFERENCES tasks(id) ON DELETE CASCADE,
  idx              INTEGER NOT NULL,
  kind             TEXT NOT NULL,                 -- plan | tool | verify | approval | answer
  tool             TEXT,
  args             JSONB,
  args_hash        TEXT,
  result           JSONB,
  status           TEXT NOT NULL DEFAULT 'pending', -- pending | ok | error | skipped
  error            TEXT,
  idempotency_key  TEXT,
  consumed_at      BIGINT,
  started_at       BIGINT,
  finished_at      BIGINT,
  UNIQUE(task_id, idx)
);
CREATE INDEX IF NOT EXISTS idx_steps_task ON task_steps(task_id, idx);
CREATE UNIQUE INDEX IF NOT EXISTS idx_steps_idem ON task_steps(task_id, idempotency_key) WHERE idempotency_key IS NOT NULL;

-- ٧) الذاكرة
CREATE TABLE IF NOT EXISTS memories (
  id                TEXT NOT NULL PRIMARY KEY,
  user_id           TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
  kind              TEXT NOT NULL,             -- preference | fact | project | task_summary
  text              TEXT NOT NULL,
  source_message_id TEXT REFERENCES messages(id) ON DELETE SET NULL,
  confidence        REAL NOT NULL DEFAULT 1.0,
  created_at        BIGINT NOT NULL,
  updated_at        BIGINT NOT NULL,
  deleted_at        BIGINT                     -- حذف ناعم: يختفي من البحث فورًا
);
CREATE INDEX IF NOT EXISTS idx_mem_user ON memories(user_id, deleted_at, updated_at DESC);

-- ٨) الموافقات
-- idempotency_key: نفس الإجراء ما يتطلبش موافقتين ولا يتنفذ مرتين.
-- consumed_at: الموافقة تتحرق بعد الاستخدام (منع إعادة التشغيل).
CREATE TABLE IF NOT EXISTS approvals (
  id               TEXT NOT NULL PRIMARY KEY,
  user_id          TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
  task_id          TEXT REFERENCES tasks(id) ON DELETE CASCADE,
  step_id          TEXT REFERENCES task_steps(id) ON DELETE SET NULL,
  action           TEXT NOT NULL,              -- send_message | delete | purchase | publish
  summary          TEXT NOT NULL,
  payload          JSONB NOT NULL,
  idempotency_key  TEXT,
  status           TEXT NOT NULL DEFAULT 'pending', -- pending | approved | rejected | expired
  created_at       BIGINT NOT NULL,
  decided_at       BIGINT,
  consumed_at      BIGINT,
  expires_at       BIGINT
);
CREATE INDEX IF NOT EXISTS idx_appr_pending ON approvals(user_id, status, created_at DESC);
CREATE UNIQUE INDEX IF NOT EXISTS idx_appr_idem ON approvals(idempotency_key) WHERE idempotency_key IS NOT NULL;

-- ٩) سجل التدقيق
CREATE TABLE IF NOT EXISTS audit_log (
  id          TEXT NOT NULL PRIMARY KEY,
  user_id     TEXT,
  action      TEXT NOT NULL,
  target      TEXT,
  result      TEXT,                            -- ok | denied | error
  detail      JSONB,
  created_at  BIGINT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_audit_user ON audit_log(user_id, created_at DESC);

-- ١٠) عدّاد الاستخدام
CREATE TABLE IF NOT EXISTS usage_counters (
  id          TEXT NOT NULL PRIMARY KEY,
  user_id     TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
  day         TEXT NOT NULL,                   -- YYYY-MM-DD بتوقيت القاهرة
  kind        TEXT NOT NULL,                   -- chat | tts | image | video | search | file | send
  count       INTEGER NOT NULL DEFAULT 0,
  updated_at  BIGINT NOT NULL,
  UNIQUE(user_id, day, kind)
);

-- ١١) أكواد الدعوة (التسجيل بكود، مش مفتوح للكل)
CREATE TABLE IF NOT EXISTS invite_codes (
  id         TEXT NOT NULL PRIMARY KEY,
  code       TEXT NOT NULL UNIQUE,
  created_by TEXT,
  note       TEXT,
  created_at BIGINT NOT NULL,
  expires_at BIGINT,
  used_at    BIGINT,
  used_by    TEXT
);
CREATE INDEX IF NOT EXISTS idx_invite_code ON invite_codes(code);

-- ١٢) المهام المجدولة (تشغل نفسها بعد شوية أو كل فترة)
CREATE TABLE IF NOT EXISTS schedules (
  id            TEXT NOT NULL PRIMARY KEY,
  user_id       TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
  goal          TEXT NOT NULL,
  every_minutes INTEGER,          -- تكرار، أو NULL لمهمة مرة واحدة
  next_run_at   BIGINT NOT NULL,
  last_run_at   BIGINT,
  enabled       BOOLEAN NOT NULL DEFAULT true,
  created_at    BIGINT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_schedule_due ON schedules(enabled, next_run_at);

-- ١٣) إشعارات المتصفح (Web Push)
-- endpoint: عنوان الاشتراك عند متصفح المستخدم، فريد لكل جهاز.
CREATE TABLE IF NOT EXISTS push_subscriptions (
  id         TEXT NOT NULL PRIMARY KEY,
  user_id    TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
  endpoint   TEXT NOT NULL UNIQUE,
  p256dh     TEXT NOT NULL,
  auth       TEXT NOT NULL,
  created_at BIGINT NOT NULL,
  last_ok_at BIGINT
);
CREATE INDEX IF NOT EXISTS idx_push_user ON push_subscriptions(user_id);

-- ١٤) إعدادات السيرفر اللي لازم تعيش بعد إعادة التشغيل (مفاتيح VAPID)
CREATE TABLE IF NOT EXISTS app_settings (
  key        TEXT NOT NULL PRIMARY KEY,
  value      TEXT NOT NULL,
  updated_at BIGINT NOT NULL
);

-- ===== ملاحظات على SQLite (للتطوير والاختبارات بس) =====
-- SQLAlchemy بيولّد DDL مختلف: INTEGER بدل BIGINT، JSON بدل JSONB،
-- وAUTOINCREMENT مش مستخدم أصلًا لأننا بنولّد المعرفات في بايثون.
-- القيود المنطقية نفسها (UNIQUE، CASCADE، الحذف الناعم) متكررة في models.py
-- وبيتحقق منها test_db.py.
