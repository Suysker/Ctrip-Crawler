#include <pthread.h>
#include <unistd.h>

static void *keep_running(void *unused) {
    (void)unused;
    for (;;) {
        pause();
    }
    return NULL;
}

int main(void) {
    pthread_t thread;
    if (pthread_create(&thread, NULL, keep_running, NULL) != 0) {
        return 2;
    }
    pthread_exit(NULL);
}
