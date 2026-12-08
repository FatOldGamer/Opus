#define WIN32_LEAN_AND_MEAN
#include <windows.h>
#include <psapi.h>
#include <stdio.h>

#define MIB ((SIZE_T)1048576)
#define STEP_LIMIT 1024

static SIZE_T private_commit(void) {
    PROCESS_MEMORY_COUNTERS_EX data = {0};
    data.cb = sizeof(data);
    if (!GetProcessMemoryInfo(GetCurrentProcess(), (PROCESS_MEMORY_COUNTERS *)&data, sizeof(data)))
        ExitProcess(10);
    return data.PrivateUsage;
}

static SIZE_T peak(HANDLE job) {
    JOBOBJECT_EXTENDED_LIMIT_INFORMATION limits = {0};
    if (!QueryInformationJobObject(job, JobObjectExtendedLimitInformation, &limits, sizeof(limits), NULL))
        ExitProcess(11);
    return limits.PeakJobMemoryUsed;
}

static int exercise(SIZE_T limit, SIZE_T final_mib) {
    HANDLE job = CreateJobObjectW(NULL, NULL);
    HANDLE port = CreateIoCompletionPort(INVALID_HANDLE_VALUE, NULL, 0, 1);
    if (!job || !port) return 2;
    JOBOBJECT_ASSOCIATE_COMPLETION_PORT events = {job, port};
    JOBOBJECT_EXTENDED_LIMIT_INFORMATION limits = {0};
    limits.BasicLimitInformation.LimitFlags = JOB_OBJECT_LIMIT_JOB_MEMORY;
    limits.JobMemoryLimit = limit;
    if (!SetInformationJobObject(job, JobObjectAssociateCompletionPortInformation, &events, sizeof(events)) ||
        !SetInformationJobObject(job, JobObjectExtendedLimitInformation, &limits, sizeof(limits)) ||
        !AssignProcessToJobObject(job, GetCurrentProcess())) return 3;

    LPVOID committed[STEP_LIMIT];
    SIZE_T timeline[STEP_LIMIT];
    SIZE_T initial = private_commit();
    SIZE_T initial_peak = peak(job);
    DWORD refusal = 0;
    SIZE_T count = 0, request = MIB, before = 0, after = 0, private_before = 0, private_after = 0;
    while (count < STEP_LIMIT) {
        before = peak(job);
        private_before = private_commit();
        if (final_mib && private_before >= limit - MIB) request = final_mib * MIB;
        LPVOID pages = VirtualAlloc(NULL, request, MEM_RESERVE | MEM_COMMIT, PAGE_READWRITE);
        refusal = pages ? ERROR_SUCCESS : GetLastError();
        after = peak(job);
        private_after = private_commit();
        if (!pages) break;
        committed[count] = pages;
        timeline[count++] = after;
    }

    DWORD memory_events = 0;
    DWORD message;
    ULONG_PTR key;
    LPOVERLAPPED related;
    while (GetQueuedCompletionStatus(port, &message, &key, &related, 20)) {
        if (message == JOB_OBJECT_MSG_JOB_MEMORY_LIMIT && (ULONG_PTR)related == GetCurrentProcessId()) ++memory_events;
    }
    if (!refusal || count == STEP_LIMIT) return 4;
    printf("{\"pid\":%lu,\"limit_bytes\":%zu,\"baseline_private_bytes\":%zu,"
           "\"baseline_peak_bytes\":%zu,\"accepted_steps\":%zu,\"last_request_bytes\":%zu,"
           "\"peak_before_failed_bytes\":%zu,\"peak_after_failed_bytes\":%zu,"
           "\"private_before_failed_bytes\":%zu,\"private_after_failed_bytes\":%zu,"
           "\"windows_error\":%lu,\"pid_limit_messages\":%lu,\"accepted_peak_bytes\":[",
           GetCurrentProcessId(), limit, initial, initial_peak, count, request, before, after,
           private_before, private_after, refusal, memory_events);
    for (SIZE_T i = 0; i < count; ++i) printf("%s%zu", i ? "," : "", timeline[i]);
    puts("]}");
    for (SIZE_T i = 0; i < count; ++i) VirtualFree(committed[i], 0, MEM_RELEASE);
    CloseHandle(port);
    CloseHandle(job);
    return 0;
}

int main(int argc, char **argv) {
    unsigned long limit_mib = 0, last_mib = 0;
    if (argc < 2 || argc > 3 || sscanf_s(argv[1], "%lu", &limit_mib) != 1 || limit_mib < 16 || limit_mib > 256)
        return 1;
    if (argc == 3 && (sscanf_s(argv[2], "%lu", &last_mib) != 1 || last_mib < 2 || last_mib > 8)) return 1;
    return exercise((SIZE_T)limit_mib * MIB, last_mib);
}
