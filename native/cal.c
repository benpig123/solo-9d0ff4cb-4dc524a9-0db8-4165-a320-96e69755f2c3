/*
 * cal.c - chromatic calibration algorithm library (the "algorithm library"
 * that was swapped in the sample batch).
 *
 * The SAME source is compiled twice with different compile definitions to
 * produce the two delivered versions.  Both versions are emitted under the
 * same file name / SONAME:
 *
 *   old version: -DCAL_VARIANT=1 -DCAL_VALUE=101  -> libcal.so (Build ID A)
 *   new version: -DCAL_VARIANT=2 -DCAL_VALUE=102  -> libcal.so (Build ID B)
 *
 * The calibration value is the deterministic output of the actually loaded
 * code version, which is exactly what the diagnostic report must attribute
 * via the ELF Build ID of the executed mapping.
 */

#ifndef CAL_VARIANT
#define CAL_VARIANT 1
#endif

#ifndef CAL_VALUE
#define CAL_VALUE 101
#endif

/*
 * Core calibration entry point.  The record number is accepted so the batch
 * driver can call it once per record; the delivered algorithm versions map
 * every record of that generation to their fixed calibration result
 * (old = 101, new = 102), matching the incident readings.
 */
/*
 * Fault-injection hook used only by the diagnostic fault scenarios.  The
 * sample arms a record number on the currently loaded instance; the next
 * call to calibrate() with that record executes a real illegal-instruction
 * trap *inside this library*, producing a genuine SIGILL whose faulting
 * instruction belongs to the delivered libcal.so mapping.
 */
static volatile int g_fault_record = 0;

void cal_set_fault_record(int record_no)
{
    g_fault_record = record_no;
}

/*
 * The faulting instruction lives at the very start of this exported
 * function.  The sample resolves it with dlsym() so it can report the
 * instruction's ELF virtual address (runtime address minus the object's
 * load bias), which is independent of the randomised load position.
 */
#if defined(__x86_64__) || defined(__i386__)
__attribute__((noinline, naked, used, visibility("default")))
void cal_fault_instruction(void)
{
    __asm__ volatile("ud2");
}
#else
__attribute__((noinline, used, visibility("default")))
void cal_fault_instruction(void)
{
    __builtin_trap();
}
#endif

int calibrate(int record_no)
{
    if (g_fault_record != 0 && record_no == g_fault_record)
        cal_fault_instruction();
    (void)record_no;
    return CAL_VALUE;
}

/* Machine-readable version tag cross-checked by the sample driver against
 * the directory it loaded the library from. */
int cal_variant(void)
{
    return CAL_VARIANT;
}

const char *cal_variant_name(void)
{
#if CAL_VARIANT == 2
    return "new-algorithm-v2";
#else
    return "old-algorithm-v1";
#endif
}

/* A small sanity helper so the driver can exercise more than one symbol. */
int cal_api_version(void)
{
    return 1;
}
