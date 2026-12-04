#ifndef _AGENT_H
#define _AGENT_H

/* COM1 mirrors the console. COM2 is the agent command channel. */
void agent_chan_init(void);
void agent_chan_poll(void);
void agent_com1_putc(char c);
int agent_free_pages(void);
int agent_paging_pages(void);
long agent_high_memory(void);

#endif
