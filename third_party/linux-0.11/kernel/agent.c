/*
 * Agent channel and system calls for the Linux 0.11 demo.
 *
 * COM1 (0x3f8) receives a copy of console output.
 * COM2 (0x2f8) speaks a line protocol:
 *   STAT / RENICE pid priority / KILL pid sig / SPIN / SYSSTAT
 *   MEM / LS path / READ path / APPS / INSTALL name
 * MEM, directory and install work run in agentd, not in the timer.
 * Replies are PROC, FILE, APP, MEM or DATA lines ended by END,
 * or a single OK / ERR / NEEDCONFIRM line.
 * STAT begins with GEN. EVENTS, CAPS and AUDIT are pulled.
 * signal waits for CONFIRM. renice can be undone. call id replays the first result.
 * A userspace sys_llm() emits "LLM - <prompt>" and waits for "LLMRESULT <text>".
 * sys_agent_ask() emits CHATREADY and waits. The host sends CHATRESULT
 * lines, CHATMORE continuations, then CHATEND. CHATEXIT leaves the dialogue.
 */

#include <errno.h>
#include <string.h>
#include <signal.h>

#include <linux/sched.h>
#include <linux/kernel.h>
#include <linux/fs.h>
#include <linux/agent.h>
#include <sys/stat.h>
#include <fcntl.h>
#include <asm/io.h>
#include <asm/segment.h>
#include <asm/system.h>

int sys_open(const char * filename, int flag, int mode);
int sys_write(unsigned int fd, char * buf, int count);
int sys_close(unsigned int fd);

#define COM1 0x3f8
#define COM2 0x2f8
#define LINE_MAX 256
#define STAT_MAX 2048
#define LLM_MAX 240
#define CHAT_MAX 2048

static char line[LINE_MAX];
static int line_len = 0;
static int spin_req = 0;
static int sys_req = 0;
static int work_req = 0;
static char pending[96];
static char job[96];

#define BIT_STAT 0x001
#define BIT_RENICE 0x002
#define BIT_SIGNAL 0x004
#define BIT_SPIN 0x008
#define BIT_MEM 0x010
#define BIT_LS 0x020
#define BIT_READ 0x040
#define BIT_INSTALL 0x080
#define BIT_LLM 0x100
#define BIT_ALL 0x1ff
#define EV_MAX 16
#define CALL_MAX 8
#define SLOT_MAX 4
#define UNDO_MAX 8
#define AUD_MAX 16

static unsigned long agent_gen = 1;
static int grant_uid = 0;
static int grant_allow = BIT_ALL;
static int grant_confirm = BIT_SIGNAL;
static unsigned long grant_expires = 0;
static char grant_prefix[32] = "/usr/root";

struct agent_ev {
	unsigned long gen;
	char action[12];
	char args[28];
};
static struct agent_ev ev_ring[EV_MAX];
static int ev_at = 0;
static int ev_n = 0;

struct agent_call {
	char id[17];
	char result[32];
};
static struct agent_call call_ring[CALL_MAX];
static int call_at = 0;

struct agent_slot {
	int used;
	int pid;
	int sig;
	char id[17];
	unsigned long expires;
};
static struct agent_slot slots[SLOT_MAX];

struct agent_undo {
	int kind;
	int pid;
	int oldpri;
};
static struct agent_undo undo_stack[UNDO_MAX];
static int undo_top = 0;

struct agent_aud {
	unsigned long gen;
	char id[17];
	char action[12];
	char args[28];
	int undoable;
};
static struct agent_aud aud_ring[AUD_MAX];
static int aud_at = 0;
static int aud_n = 0;
static struct task_struct *agent_task = NULL;
static char llm_out[LLM_MAX];
static int llm_done = 0;
static struct task_struct *llm_task = NULL;
static char chat_out[CHAT_MAX];
static int chat_len = 0;
static int chat_done = 0;
static int chat_exit = 0;
static struct task_struct *chat_task = NULL;
static char snap_irq[STAT_MAX];
static char snap_sys[STAT_MAX];
static char ctl_buf[STAT_MAX];

static void uart_init(int port)
{
	outb_p(0x80, port + 3);
	outb_p(0x01, port);		/* divisor 1 -> 115200 */
	outb_p(0x00, port + 1);
	outb_p(0x03, port + 3);		/* 8N1 */
	outb_p(0x0b, port + 4);		/* DTR, RTS, OUT2 */
	outb_p(0x00, port + 1);		/* interrupts off */
	(void)inb(port);
}

static void uart_putc(int port, char c)
{
	int i;

	for (i = 0; i < 100000; i++)
		if (inb(port + 5) & 0x20)
			break;
	if (!(inb(port + 5) & 0x20))
		return;
	outb(c, port);
}

void agent_com1_putc(char c)
{
	uart_putc(COM1, c);
}

static void com2_putc(char c)
{
	uart_putc(COM2, c);
}

static void com2_puts(const char *s)
{
	while (*s)
		com2_putc(*s++);
}

static char *put_u(char *p, char *end, unsigned long n)
{
	char tmp[16];
	int i;

	i = 0;
	if (!n) {
		if (p < end)
			*p++ = '0';
		return p;
	}
	while (n && i < 16) {
		tmp[i++] = '0' + (n % 10);
		n /= 10;
	}
	while (i && p < end)
		*p++ = tmp[--i];
	return p;
}

static char *put_s(char *p, char *end, const char *s)
{
	while (*s && p < end)
		*p++ = *s++;
	return p;
}

static void copy_cap(char *dst, const char *src, int n)
{
	int i;

	if (n <= 0)
		return;
	i = 0;
	if (!src)
		src = "";
	while (src[i] && i < n - 1) {
		dst[i] = src[i];
		i++;
	}
	dst[i] = 0;
}

static int starts(const char *s, const char *prefix)
{
	while (*prefix) {
		if (*s++ != *prefix++)
			return 0;
	}
	return 1;
}

static int format_stat(char *buf, int cap)
{
	int i;
	char *p;
	char *end;
	struct task_struct *t;

	p = buf;
	end = buf + cap - 8;
	p = put_s(p, end, "GEN ");
	p = put_u(p, end, agent_gen);
	if (p < end)
		*p++ = '\n';
	for (i = 0; i < NR_TASKS; i++) {
		t = task[i];
		if (!t)
			continue;
		if (grant_uid && t->uid != grant_uid)
			continue;
		if (p + 80 >= end)
			break;
		p = put_s(p, end, "PROC pid=");
		p = put_u(p, end, t->pid);
		p = put_s(p, end, " state=");
		p = put_u(p, end, t->state < 0 ? 0 : (unsigned long) t->state);
		p = put_s(p, end, " counter=");
		p = put_u(p, end, t->counter < 0 ? 0 : (unsigned long) t->counter);
		p = put_s(p, end, " priority=");
		p = put_u(p, end, t->priority < 0 ? 0 : (unsigned long) t->priority);
		p = put_s(p, end, " signal=");
		p = put_u(p, end, (unsigned long) t->signal);
		if (p < end)
			*p++ = '\n';
	}
	p = put_s(p, end, "END\n");
	*p = 0;
	return p - buf;
}

static int copy_to_user(char *dst, const char *src, int n)
{
	int i;

	verify_area(dst, n);
	for (i = 0; i < n; i++)
		put_fs_byte(src[i], dst + i);
	return n;
}

static int copy_from_user_str(char *dst, const char *src, int max)
{
	int i;
	char c;

	for (i = 0; i < max - 1; i++) {
		c = get_fs_byte(src + i);
		dst[i] = c;
		if (!c)
			return i;
	}
	dst[i] = 0;
	return i;
}

static struct task_struct *find_pid(int pid)
{
	int i;

	if (pid <= 0)
		return NULL;
	for (i = 0; i < NR_TASKS; i++)
		if (task[i] && task[i]->pid == pid)
			return task[i];
	return NULL;
}

static void wake_agent(void)
{
	if (agent_task)
		agent_task->state = TASK_RUNNING;
}

static int do_renice(int pid, int priority, int *oldp)
{
	struct task_struct *t;

	if (pid < 2)
		return -EINVAL;
	if (priority < 1)
		priority = 1;
	if (priority > 64)
		priority = 64;
	t = find_pid(pid);
	if (!t)
		return -ESRCH;
	if (oldp)
		*oldp = t->priority;
	t->priority = priority;
	t->counter = priority;
	return 0;
}

static int do_kill_pid(int pid, int sig)
{
	struct task_struct *t;

	if (pid < 2 || sig < 1 || sig > 32)
		return -EINVAL;
	t = find_pid(pid);
	if (!t)
		return -ESRCH;
	t->signal |= 1 << (sig - 1);
	if (t->state == TASK_INTERRUPTIBLE)
		t->state = TASK_RUNNING;
	return 0;
}

static int parse_i(char **pp)
{
	char *p;
	int n;
	int any;

	p = *pp;
	while (*p == ' ')
		p++;
	n = 0;
	any = 0;
	while (*p >= '0' && *p <= '9') {
		any = 1;
		n = n * 10 + (*p - '0');
		p++;
	}
	*pp = p;
	if (!any)
		return -1;
	return n;
}

static void com2_u(unsigned long n)
{
	char tmp[16];
	char *p;

	p = tmp + sizeof(tmp) - 1;
	*p = 0;
	if (!n) {
		com2_putc('0');
		return;
	}
	while (n) {
		*--p = '0' + (n % 10);
		n /= 10;
	}
	com2_puts(p);
}

static int defer(char *s)
{
	int n;

	if (work_req)
		return -1;
	n = 0;
	while (s[n] && n < (int)sizeof(pending) - 1) {
		pending[n] = s[n];
		n++;
	}
	pending[n] = 0;
	work_req = 1;
	wake_agent();
	return 0;
}

static int arg_copy(char *dst, int max, const char *src)
{
	int n;

	while (*src == ' ')
		src++;
	if (!*src)
		return -1;
	n = 0;
	while (src[n] && src[n] != ' ') {
		if (n >= max - 1)
			return -1;
		dst[n] = src[n];
		n++;
	}
	if (src[n])
		return -1;
	dst[n] = 0;
	return n;
}

static int safe_path(const char *s)
{
	int i;
	char c;

	if (s[0] != '/')
		return 0;
	for (i = 0; (c = s[i]); i++) {
		if (c == '.' && s[i + 1] == '.')
			return 0;
		if (!((c >= 'a' && c <= 'z') || (c >= 'A' && c <= 'Z') ||
		      (c >= '0' && c <= '9') || c == '/' || c == '.' ||
		      c == '_' || c == '-'))
			return 0;
		if (i > 40)
			return 0;
	}
	return 1;
}

static int safe_name(const char *s)
{
	int n;
	char c;

	n = 0;
	while ((c = s[n])) {
		if (!((c >= 'a' && c <= 'z') || (c >= 'A' && c <= 'Z') ||
		      (c >= '0' && c <= '9') || c == '_'))
			return 0;
		n++;
		if (n > 8)
			return 0;
	}
	return n > 0;
}

static struct m_inode *lookup(const char *path)
{
	unsigned long oldfs;
	struct m_inode *inode;

	oldfs = get_fs();
	set_fs(get_ds());
	inode = namei(path);
	set_fs(oldfs);
	return inode;
}

static void emit_entries(const char *tag, struct m_inode *inode)
{
	int block, i, seen, nr, k, total;
	struct buffer_head *bh;
	struct dir_entry *de;
	char name[NAME_LEN + 1];

	total = inode->i_size / sizeof(struct dir_entry);
	if (total > 192)
		total = 192;
	seen = 0;
	for (block = 0; seen < total && block < 7; block++) {
		nr = bmap(inode, block);
		if (!nr)
			break;
		bh = bread(inode->i_dev, nr);
		if (!bh)
			break;
		de = (struct dir_entry *) bh->b_data;
		for (i = 0; i < DIR_ENTRIES_PER_BLOCK && seen < total; i++, seen++) {
			if (!de[i].inode)
				continue;
			for (k = 0; k < NAME_LEN; k++) {
				name[k] = de[i].name[k];
				if (!name[k])
					break;
			}
			name[k] = 0;
			com2_puts(tag);
			com2_putc(' ');
			com2_puts(name);
			com2_putc('\n');
		}
		brelse(bh);
	}
}

static void do_mem(void)
{
	com2_puts("MEM free_pages=");
	com2_u(agent_free_pages());
	com2_puts(" total_pages=");
	com2_u(agent_paging_pages());
	com2_puts(" high=");
	com2_u(agent_high_memory());
	com2_puts(" buffers=");
	com2_u(nr_buffers);
	com2_putc('\n');
	com2_puts("END\n");
}

static void do_ls(const char *path)
{
	struct m_inode *inode;

	inode = lookup(path);
	if (!inode || !S_ISDIR(inode->i_mode)) {
		if (inode)
			iput(inode);
		com2_puts("ERR\n");
		return;
	}
	emit_entries("FILE", inode);
	iput(inode);
	com2_puts("END\n");
}

static void do_read(const char *path)
{
	struct m_inode *inode;
	struct buffer_head *bh;
	int nr, n, i;
	char ch;

	inode = lookup(path);
	if (!inode || !S_ISREG(inode->i_mode)) {
		if (inode)
			iput(inode);
		com2_puts("ERR\n");
		return;
	}
	com2_puts("DATA ");
	n = inode->i_size;
	if (n > 160)
		n = 160;
	if (n > 0 && (nr = bmap(inode, 0))) {
		bh = bread(inode->i_dev, nr);
		if (bh) {
			for (i = 0; i < n; i++) {
				ch = bh->b_data[i];
				if (ch == '\n' || ch == '\r' || ch == '\t')
					ch = ' ';
				else if (ch < 32 || ch > 126)
					ch = '.';
				com2_putc(ch);
			}
			brelse(bh);
		}
	}
	com2_putc('\n');
	iput(inode);
	com2_puts("END\n");
}

static int install_bin(const char *name)
{
	char path[24];
	char *p;
	unsigned long oldfs;
	int fd, n, i;
	struct m_inode *inode;
	static char payload[] = "installed\n";

	p = path;
	*p++ = '/';
	*p++ = 'b';
	*p++ = 'i';
	*p++ = 'n';
	*p++ = '/';
	for (i = 0; name[i]; i++)
		*p++ = name[i];
	*p = 0;
	inode = lookup(path);
	if (inode) {
		iput(inode);
		return 0;
	}
	oldfs = get_fs();
	set_fs(get_ds());
	fd = sys_open(path, O_CREAT | O_WRONLY, 0755);
	n = -1;
	if (fd >= 0) {
		n = sys_write(fd, payload, 10);
		sys_close(fd);
	}
	set_fs(oldfs);
	if (fd < 0 || n != 10)
		return -1;
	return 0;
}

static void do_apps(void)
{
	struct m_inode *inode;

	inode = lookup("/bin");
	if (!inode || !S_ISDIR(inode->i_mode)) {
		if (inode)
			iput(inode);
		com2_puts("ERR\n");
		return;
	}
	emit_entries("APP", inode);
	iput(inode);
	com2_puts("END\n");
}

static void com1_puts(const char *s)
{
	while (*s)
		agent_com1_putc(*s++);
}

static void mirror(const char *s)
{
	com1_puts(s);
	agent_com1_putc('\n');
}

static int allowed(int bit, int writing)
{
	if (!(grant_allow & bit))
		return 0;
	if (writing && grant_expires && jiffies > grant_expires)
		return 0;
	return 1;
}

static int prefix_ok(const char *path)
{
	int i;

	if (!grant_uid)
		return 1;
	for (i = 0; grant_prefix[i]; i++) {
		if (path[i] != grant_prefix[i])
			return 0;
	}
	return path[i] == 0 || path[i] == '/';
}

static void take_id(char *s, char *id)
{
	char *p;
	int n;

	id[0] = 0;
	for (p = s; *p; p++) {
		if (!(p[0] == ' ' && p[1] == 'i' && p[2] == 'd' && p[3] == '='))
			continue;
		n = 0;
		p += 4;
		while (*p && *p != ' ' && n < 16) {
			if (!((*p >= 'a' && *p <= 'z') || (*p >= 'A' && *p <= 'Z') ||
			      (*p >= '0' && *p <= '9')))
				break;
			id[n++] = *p++;
		}
		id[n] = 0;
		*(p - n - 4) = 0;
		return;
	}
}

static void remember(const char *id, const char *text)
{
	int i;

	if (!id || !id[0])
		return;
	for (i = 0; i < CALL_MAX; i++) {
		if (call_ring[i].id[0] && !strcmp(call_ring[i].id, id)) {
			copy_cap(call_ring[i].result, text, 32);
			return;
		}
	}
	copy_cap(call_ring[call_at].id, id, 17);
	copy_cap(call_ring[call_at].result, text, 32);
	call_at = (call_at + 1) % CALL_MAX;
}

static int replay(const char *id)
{
	int i;

	if (!id || !id[0])
		return 0;
	for (i = 0; i < CALL_MAX; i++) {
		if (call_ring[i].id[0] && !strcmp(call_ring[i].id, id)) {
			com2_puts(call_ring[i].result);
			com2_putc('\n');
			return 1;
		}
	}
	return 0;
}

static void reply_text(const char *id, const char *text)
{
	remember(id, text);
	com2_puts(text);
	com2_putc('\n');
}

static void push_undo(int kind, int pid, int oldpri)
{
	int i;

	if (undo_top >= UNDO_MAX) {
		for (i = 1; i < UNDO_MAX; i++)
			undo_stack[i - 1] = undo_stack[i];
		undo_top = UNDO_MAX - 1;
	}
	undo_stack[undo_top].kind = kind;
	undo_stack[undo_top].pid = pid;
	undo_stack[undo_top].oldpri = oldpri;
	undo_top++;
}

static void push_event(const char *action, const char *args)
{
	struct agent_ev *e;

	e = &ev_ring[ev_at];
	e->gen = agent_gen;
	copy_cap(e->action, action, 12);
	copy_cap(e->args, args, 28);
	ev_at = (ev_at + 1) % EV_MAX;
	if (ev_n < EV_MAX)
		ev_n++;
}

static void audit_commit(const char *id, const char *action, const char *args,
		int undoable, int undo_kind, int pid, int oldpri)
{
	struct agent_aud *a;
	char line[96];
	char *p;
	char *end;

	if (undo_kind == 1)
		push_undo(1, pid, oldpri);
	else if (undo_kind == 0)
		push_undo(0, 0, 0);
	agent_gen++;
	push_event(action, args);
	a = &aud_ring[aud_at];
	a->gen = agent_gen;
	copy_cap(a->id, id && id[0] ? id : "-", 17);
	copy_cap(a->action, action, 12);
	copy_cap(a->args, args, 28);
	a->undoable = undoable;
	aud_at = (aud_at + 1) % AUD_MAX;
	if (aud_n < AUD_MAX)
		aud_n++;
	p = line;
	end = line + sizeof(line) - 1;
	p = put_s(p, end, "AUDIT gen=");
	p = put_u(p, end, a->gen);
	p = put_s(p, end, " id=");
	p = put_s(p, end, a->id);
	p = put_s(p, end, " ");
	p = put_s(p, end, action);
	p = put_s(p, end, " ");
	p = put_s(p, end, args);
	p = put_s(p, end, " undoable=");
	p = put_u(p, end, undoable);
	*p = 0;
	mirror(line);
}

static void emit_events(unsigned long since)
{
	int start, i;
	unsigned long oldest;

	if (!ev_n) {
		com2_puts("END\n");
		return;
	}
	start = ev_at - ev_n;
	while (start < 0)
		start += EV_MAX;
	oldest = ev_ring[start].gen;
	if (since && since + 1 < oldest) {
		com2_puts("GAP ");
		com2_u(oldest);
		com2_putc('\n');
	}
	for (i = 0; i < ev_n; i++) {
		struct agent_ev *e = &ev_ring[(start + i) % EV_MAX];

		if (e->gen <= since)
			continue;
		com2_puts("EV gen=");
		com2_u(e->gen);
		com2_puts(" action=");
		com2_puts(e->action);
		com2_puts(" args=");
		com2_puts(e->args);
		com2_putc('\n');
	}
	com2_puts("END\n");
}

static void emit_audit(unsigned long since)
{
	int start, i;
	unsigned long oldest;

	if (!aud_n) {
		com2_puts("END\n");
		return;
	}
	start = aud_at - aud_n;
	while (start < 0)
		start += AUD_MAX;
	oldest = aud_ring[start].gen;
	if (since && since + 1 < oldest) {
		com2_puts("GAP ");
		com2_u(oldest);
		com2_putc('\n');
	}
	for (i = 0; i < aud_n; i++) {
		struct agent_aud *a = &aud_ring[(start + i) % AUD_MAX];

		if (a->gen <= since)
			continue;
		com2_puts("AUD gen=");
		com2_u(a->gen);
		com2_puts(" id=");
		com2_puts(a->id);
		com2_puts(" action=");
		com2_puts(a->action);
		com2_puts(" args=");
		com2_puts(a->args);
		com2_puts(" undoable=");
		com2_u(a->undoable);
		com2_putc('\n');
	}
	com2_puts("END\n");
}

static void emit_cap(const char *name, int bit)
{
	if (!(grant_allow & bit))
		return;
	com2_puts("CAP ");
	com2_puts(name);
	if (grant_confirm & bit)
		com2_puts(" confirm=1");
	else
		com2_puts(" confirm=0");
	com2_putc('\n');
}

static void do_caps(void)
{
	emit_cap("process.list", BIT_STAT);
	emit_cap("process.renice", BIT_RENICE);
	emit_cap("process.signal", BIT_SIGNAL);
	emit_cap("process.spin", BIT_SPIN);
	emit_cap("memory.stat", BIT_MEM);
	emit_cap("fs.list", BIT_LS);
	emit_cap("fs.read", BIT_READ);
	emit_cap("app.list", BIT_LS);
	emit_cap("app.install", BIT_INSTALL);
	emit_cap("llm.complete", BIT_LLM);
	com2_puts("END\n");
}

static int alloc_slot(int pid, int sig, const char *id)
{
	int i;

	for (i = 0; i < SLOT_MAX; i++) {
		if (slots[i].used && slots[i].expires && jiffies > slots[i].expires)
			slots[i].used = 0;
		if (slots[i].used)
			continue;
		slots[i].used = 1;
		slots[i].pid = pid;
		slots[i].sig = sig;
		copy_cap(slots[i].id, id ? id : "", 17);
		slots[i].expires = jiffies + 30 * HZ;
		return i + 1;
	}
	return 0;
}

static void reply_need(const char *id, int slot, int pid, int sig)
{
	char buf[32];
	char note[64];
	char *p;
	char *end;

	p = buf;
	end = buf + sizeof(buf) - 1;
	p = put_s(p, end, "NEEDCONFIRM ");
	p = put_u(p, end, slot);
	*p = 0;
	remember(id, buf);
	com2_puts(buf);
	com2_putc('\n');
	p = note;
	end = note + sizeof(note) - 1;
	p = put_s(p, end, "CONFIRM? id=");
	p = put_u(p, end, slot);
	p = put_s(p, end, " KILL pid=");
	p = put_u(p, end, pid);
	p = put_s(p, end, " sig=");
	p = put_u(p, end, sig);
	*p = 0;
	mirror(note);
}

static void do_confirm(int n)
{
	struct agent_slot *s;
	char args[28];
	char saved[17];
	char *p;
	char *end;

	if (n < 1 || n > SLOT_MAX || !slots[n - 1].used) {
		com2_puts("ERR\n");
		return;
	}
	s = &slots[n - 1];
	if (s->expires && jiffies > s->expires) {
		s->used = 0;
		com2_puts("ERR\n");
		return;
	}
	if (do_kill_pid(s->pid, s->sig)) {
		s->used = 0;
		com2_puts("ERR\n");
		return;
	}
	copy_cap(saved, s->id, 17);
	p = args;
	end = args + sizeof(args) - 1;
	p = put_s(p, end, "pid=");
	p = put_u(p, end, s->pid);
	p = put_s(p, end, ",sig=");
	p = put_u(p, end, s->sig);
	*p = 0;
	s->used = 0;
	remember(saved, "OK");
	audit_commit(saved, "KILL", args, 0, 0, 0, 0);
	com2_puts("OK\n");
}

static void do_undo(void)
{
	struct agent_undo *u;
	char args[28];
	char *p;
	char *end;
	int pid;
	int oldpri;

	if (!undo_top) {
		com2_puts("ERR\n");
		return;
	}
	u = &undo_stack[undo_top - 1];
	if (!u->kind) {
		com2_puts("ERR not-undoable\n");
		return;
	}
	pid = u->pid;
	oldpri = u->oldpri;
	if (do_renice(pid, oldpri, NULL)) {
		com2_puts("ERR\n");
		return;
	}
	undo_top--;
	p = args;
	end = args + sizeof(args) - 1;
	p = put_s(p, end, "pid=");
	p = put_u(p, end, pid);
	p = put_s(p, end, ",pri=");
	p = put_u(p, end, oldpri);
	*p = 0;
	audit_commit("-", "UNDO", args, 0, -1, 0, 0);
	com2_puts("OK\n");
}

static void do_rollback(void)
{
	int n;
	char args[28];
	char *p;
	char *end;

	n = 0;
	while (undo_top) {
		struct agent_undo *u = &undo_stack[undo_top - 1];

		if (!u->kind)
			break;
		if (do_renice(u->pid, u->oldpri, NULL))
			break;
		undo_top--;
		n++;
	}
	p = args;
	end = args + sizeof(args) - 1;
	p = put_s(p, end, "n=");
	p = put_u(p, end, n);
	*p = 0;
	audit_commit("-", "ROLLBACK", args, 0, -1, 0, 0);
	com2_puts("ROLLED ");
	com2_u(n);
	com2_putc('\n');
	com2_puts("OK\n");
}

static void do_grant(char *p)
{
	int uid, allow, confirm, ttl;

	uid = parse_i(&p);
	allow = parse_i(&p);
	confirm = parse_i(&p);
	ttl = parse_i(&p);
	if (uid < 0 || allow < 0 || confirm < 0 || ttl < 0) {
		com2_puts("ERR\n");
		return;
	}
	grant_uid = uid;
	grant_allow = allow;
	grant_confirm = confirm;
	if (ttl)
		grant_expires = jiffies + (unsigned long) ttl * HZ;
	else
		grant_expires = 0;
	com2_puts("OK\n");
}

static unsigned long parse_since(char *s, int skip)
{
	char *p;
	int v;

	p = s + skip;
	if (*p != ' ')
		return 0;
	v = parse_i(&p);
	if (v < 0)
		return 0;
	return (unsigned long) v;
}

static void run_job(void)
{
	char id[17];
	char arg[48];

	take_id(job, id);
	if (starts(job, "INSTALL ") && replay(id))
		return;
	if (!strcmp(job, "MEM")) {
		if (!allowed(BIT_MEM, 0))
			com2_puts("ERR\n");
		else
			do_mem();
		return;
	}
	if (!strcmp(job, "APPS")) {
		if (!allowed(BIT_LS, 0))
			com2_puts("ERR\n");
		else
			do_apps();
		return;
	}
	if (starts(job, "LS ")) {
		if (!allowed(BIT_LS, 0) ||
		    arg_copy(arg, (int)sizeof(arg), job + 3) < 0 ||
		    !safe_path(arg) || !prefix_ok(arg))
			com2_puts("ERR\n");
		else
			do_ls(arg);
		return;
	}
	if (starts(job, "READ ")) {
		if (!allowed(BIT_READ, 0) ||
		    arg_copy(arg, (int)sizeof(arg), job + 5) < 0 ||
		    !safe_path(arg) || !prefix_ok(arg))
			com2_puts("ERR\n");
		else
			do_read(arg);
		return;
	}
	if (starts(job, "INSTALL ")) {
		if (!allowed(BIT_INSTALL, 1) ||
		    arg_copy(arg, 16, job + 8) < 0 ||
		    !safe_name(arg) || install_bin(arg))
			reply_text(id, "ERR");
		else {
			audit_commit(id, "INSTALL", arg, 0, 0, 0, 0);
			reply_text(id, "OK");
		}
		return;
	}
	com2_puts("ERR\n");
}

static void handle_line(char *s)
{
	char *p;
	char id[17];
	char args[28];
	char *bp;
	char *bend;
	int pid;
	int arg;
	int n;
	int oldpri;
	int slot;

	while (*s == ' ')
		s++;
	if (!*s)
		return;
	if (!strcmp(s, "STAT")) {
		if (!allowed(BIT_STAT, 0)) {
			com2_puts("ERR\n");
			return;
		}
		n = format_stat(snap_irq, STAT_MAX);
		com2_puts(snap_irq);
		(void)n;
		return;
	}
	if (!strcmp(s, "CAPS")) {
		do_caps();
		return;
	}
	if (starts(s, "EVENTS")) {
		emit_events(parse_since(s, 6));
		return;
	}
	if (starts(s, "AUDIT")) {
		emit_audit(parse_since(s, 5));
		return;
	}
	if (starts(s, "GRANT ")) {
		do_grant(s + 6);
		return;
	}
	if (starts(s, "CONFIRM ")) {
		p = s + 8;
		n = parse_i(&p);
		if (n < 0)
			com2_puts("ERR\n");
		else
			do_confirm(n);
		return;
	}
	if (!strcmp(s, "UNDO")) {
		do_undo();
		return;
	}
	if (!strcmp(s, "ROLLBACK")) {
		do_rollback();
		return;
	}
	if (starts(s, "RENICE ")) {
		take_id(s, id);
		if (replay(id))
			return;
		if (!allowed(BIT_RENICE, 1)) {
			reply_text(id, "ERR");
			return;
		}
		p = s + 7;
		pid = parse_i(&p);
		arg = parse_i(&p);
		if (pid < 0 || arg < 0 || do_renice(pid, arg, &oldpri)) {
			reply_text(id, "ERR");
			return;
		}
		bp = args;
		bend = args + sizeof(args) - 1;
		bp = put_s(bp, bend, "pid=");
		bp = put_u(bp, bend, pid);
		bp = put_s(bp, bend, ",pri=");
		bp = put_u(bp, bend, arg);
		*bp = 0;
		audit_commit(id, "RENICE", args, 1, 1, pid, oldpri);
		reply_text(id, "OK");
		return;
	}
	if (starts(s, "KILL ")) {
		take_id(s, id);
		if (replay(id))
			return;
		if (!allowed(BIT_SIGNAL, 1)) {
			reply_text(id, "ERR");
			return;
		}
		p = s + 5;
		pid = parse_i(&p);
		arg = parse_i(&p);
		if (pid < 2 || arg < 1) {
			reply_text(id, "ERR");
			return;
		}
		if (grant_confirm & BIT_SIGNAL) {
			slot = alloc_slot(pid, arg, id);
			if (!slot)
				reply_text(id, "ERR");
			else
				reply_need(id, slot, pid, arg);
			return;
		}
		if (do_kill_pid(pid, arg)) {
			reply_text(id, "ERR");
			return;
		}
		bp = args;
		bend = args + sizeof(args) - 1;
		bp = put_s(bp, bend, "pid=");
		bp = put_u(bp, bend, pid);
		bp = put_s(bp, bend, ",sig=");
		bp = put_u(bp, bend, arg);
		*bp = 0;
		audit_commit(id, "KILL", args, 0, 0, 0, 0);
		reply_text(id, "OK");
		return;
	}
	if (!strcmp(s, "SPIN") || starts(s, "SPIN ")) {
		take_id(s, id);
		if (replay(id))
			return;
		if (!allowed(BIT_SPIN, 1)) {
			reply_text(id, "ERR");
			return;
		}
		spin_req = 1;
		wake_agent();
		audit_commit(id, "SPIN", "spin", 0, -1, 0, 0);
		reply_text(id, "OK");
		return;
	}
	if (!strcmp(s, "SYSSTAT")) {
		sys_req = 1;
		wake_agent();
		com2_puts("OK\n");
		return;
	}
	if (!strcmp(s, "CHATEXIT")) {
		chat_exit = 1;
		chat_done = 1;
		if (chat_task)
			chat_task->state = TASK_RUNNING;
		return;
	}
	if (!strcmp(s, "CHATEND")) {
		chat_done = 1;
		if (chat_task)
			chat_task->state = TASK_RUNNING;
		return;
	}
	if (starts(s, "CHATMORE") || starts(s, "CHATRESULT")) {
		p = starts(s, "CHATMORE") ? s + 8 : s + 10;
		if (*p == ' ')
			p++;
		if (starts(s, "CHATRESULT") && chat_len && chat_len < CHAT_MAX - 1)
			chat_out[chat_len++] = '\n';
		while (*p && chat_len < CHAT_MAX - 1)
			chat_out[chat_len++] = *p++;
		chat_out[chat_len] = 0;
		return;
	}
	if (starts(s, "LLMRESULT")) {
		p = s + 9;
		if (*p == ' ')
			p++;
		n = 0;
		while (*p && n < LLM_MAX - 1)
			llm_out[n++] = *p++;
		llm_out[n] = 0;
		llm_done = 1;
		if (llm_task)
			llm_task->state = TASK_RUNNING;
		return;
	}
	if (!strcmp(s, "MEM") || !strcmp(s, "APPS") || starts(s, "LS ") ||
	    starts(s, "READ ") || starts(s, "INSTALL ")) {
		if (defer(s))
			com2_puts("ERR\n");
		return;
	}
	com2_puts("ERR\n");
}

void agent_chan_init(void)
{
	uart_init(COM1);
	uart_init(COM2);
	line_len = 0;
	com2_puts("READY\n");
}

void agent_chan_poll(void)
{
	int budget;
	unsigned char c;

	budget = 32;
	while (budget-- && (inb(COM2 + 5) & 0x01)) {
		c = inb(COM2);
		if (c == '\r')
			continue;
		if (c != '\n') {
			if (line_len < LINE_MAX - 1)
				line[line_len++] = c;
			continue;
		}
		line[line_len] = 0;
		line_len = 0;
		handle_line(line);
	}
}

int sys_agent_stat(char *buf, int len)
{
	int n;

	if (len <= 1)
		return -EINVAL;
	n = format_stat(snap_sys, STAT_MAX);
	if (n >= len)
		n = len - 1;
	snap_sys[n] = 0;
	copy_to_user(buf, snap_sys, n + 1);
	return n;
}

int sys_agent_ctl(int cmd, unsigned long a, unsigned long b)
{
	int n;
	int i;

	if (cmd == 1) {
		if (!allowed(BIT_RENICE, 1) || (grant_confirm & BIT_RENICE))
			return -EPERM;
		return do_renice((int)a, (int)b, NULL);
	}
	if (cmd == 2) {
		if (!allowed(BIT_SIGNAL, 1) || (grant_confirm & BIT_SIGNAL))
			return -EPERM;
		return do_kill_pid((int)a, (int)b);
	}
	if (cmd == 3) {
		/* Dump a user buffer (produced by sys_agent_stat) to COM2. */
		if (!a || b <= 0 || b > STAT_MAX - 1)
			return -EINVAL;
		n = (int)b;
		for (i = 0; i < n; i++)
			ctl_buf[i] = get_fs_byte((char *)a + i);
		ctl_buf[n] = 0;
		com2_puts("SYS\n");
		com2_puts(ctl_buf);
		if (n == 0 || ctl_buf[n - 1] != '\n')
			com2_putc('\n');
		return n;
	}
	if (cmd == 4) {
		run_job();
		return 0;
	}
	return -EINVAL;
}

int sys_llm(char *in, char *out, int outlen)
{
	int n;

	if (!in || !out || outlen <= 1)
		return -EINVAL;
	copy_from_user_str(llm_out, in, LLM_MAX);
	llm_done = 0;
	llm_task = current;
	com2_puts("LLM - ");
	com2_puts(llm_out);
	com2_putc('\n');
	cli();
	while (!llm_done) {
		current->state = TASK_INTERRUPTIBLE;
		sti();
		schedule();
		cli();
	}
	sti();
	llm_task = NULL;
	n = 0;
	while (llm_out[n] && n < outlen - 1)
		n++;
	llm_out[n] = 0;
	copy_to_user(out, llm_out, n + 1);
	return n;
}

int sys_agent_ask(char *in, char *out, int outlen)
{
	int n;

	if (!out || outlen <= 1)
		return -EINVAL;
	if (!allowed(BIT_LLM, 1))
		return -EPERM;
	(void)in;
	chat_len = 0;
	chat_out[0] = 0;
	chat_done = 0;
	chat_exit = 0;
	chat_task = current;
	com2_puts("CHATREADY\n");
	cli();
	while (!chat_done) {
		current->state = TASK_INTERRUPTIBLE;
		sti();
		schedule();
		cli();
	}
	sti();
	chat_task = NULL;
	if (chat_exit)
		return -EINTR;
	n = chat_len;
	if (n > outlen - 1)
		n = outlen - 1;
	chat_out[n] = 0;
	copy_to_user(out, chat_out, n + 1);
	return n;
}

int sys_agent_wait(void)
{
	int i;

	agent_task = current;
	for (;;) {
		cli();
		if (work_req) {
			for (i = 0; i < (int)sizeof(job); i++)
				job[i] = pending[i];
			work_req = 0;
			pending[0] = 0;
			sti();
			return 3;
		}
		if (spin_req) {
			spin_req = 0;
			sti();
			return 1;
		}
		if (sys_req) {
			sys_req = 0;
			sti();
			return 2;
		}
		current->state = TASK_INTERRUPTIBLE;
		sti();
		schedule();
		current->state = TASK_RUNNING;
	}
}
