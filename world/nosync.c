/* Test world only: turns disk flushes into nothing, so 50 moves at once don't queue for one disk.
   A killed process loses nothing this way (the kernel still has the data); only a power cut would. */
int fsync(int fd) { (void)fd; return 0; }
int fdatasync(int fd) { (void)fd; return 0; }
int msync(void *a, unsigned long n, int f) { (void)a; (void)n; (void)f; return 0; }
int sync_file_range(int fd, long o, long n, unsigned f) { (void)fd; (void)o; (void)n; (void)f; return 0; }
