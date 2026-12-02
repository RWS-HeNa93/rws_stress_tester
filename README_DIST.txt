RWS Stress Tester - Operator Guide
==================================

RWS Stress Tester runs hardware stress tests on a Windows PC, watches temperatures and errors
while they run, and produces a PDF System Stability Certificate. It controls these bundled tools:
- y-cruncher        CPU, RAM and PSU load (checks its own results)
- FurMark           GPU and video memory (VRAM) load, with an artifact scanner
- DiskSpd           storage load
- LibreHardwareMonitor   temperature, load, clock and power readings

If every selected test passes, the verdict is CERTIFIED STABLE, whatever the test durations.
Choosing sensible durations is up to the technician.

WARNING: stress tests push hardware to its thermal and power limits. Run them only on machines
you are responsible for, with working cooling. The software is provided as is, without warranty
of any kind (see LICENSE.txt).


QUICK START
-----------
1. If you received this as a ZIP download: right-click the ZIP > Properties > tick Unblock >
   OK, then extract it. (Otherwise Windows may block the bundled engines.)
2. Keep the whole folder together. RWS_StressTester.exe needs the Engines\ folder next to it.
3. Right-click RWS_StressTester.exe > Run as administrator.
4. First time on a machine: the app offers to install the PawnIO driver if it is missing
   (needed for CPU temperature; no restart needed, the running app picks it up). It then
   assigns the sensors automatically and opens Review Sensor Assignment: check each reading
   shows the right device and a live value, fix any that look wrong, and click Approve.
   CPU Temperature and GPU Temperature must be assigned, or the thermal kill switch cannot
   protect the hardware.
5. Switch on the tests to run, set minutes for each, and press Start diagnostics.
   CPU and RAM have an Advanced button for choosing their routines (see ADVANCED).
6. When the run ends, read the verdict, open any failed phase's log, and collect the PDF
   from the reports\ folder.


THE TESTS
---------
Phases always run in this order: CPU, RAM, GPU, VRAM, Storage (R), Storage (W), PSU.
Each card has Time (min) plus the fields below.

CPU
  y-cruncher with 2 GB of memory. Routines, most valuable first:
  SFTv4, BKT, Core cycling, VT3, SNT, SVT, N63. Core cycling loads one core at a time, the
  rest of them every core at once. Covers maximum heat and power, high all-core clocks, every
  core's own highest boost clock, larger working sets, and the load changes between routines.
  Finds unstable core voltage, boost and Curve Optimizer / undervolt settings.
  One more routine, Single core, runs only when chosen under Advanced (see ADVANCED).

RAM  - Fill to (%) and Safety margin (GB): how full the memory gets during the test
  y-cruncher routines VT3, FFTv4, N63 with enough memory to bring the whole system's memory
  use to the Fill to percentage (default 90%), while always leaving at least the safety
  margin free for Windows and this app (default 2 GB). The amount is worked out when the
  phase starts, from what is in use at that moment, and shown in the console.
  The safety margin wins when the two disagree: on a 16 GB PC with a 2 GB margin, memory
  stops at about 88%. Finds unstable RAM, memory controller and fabric settings
  (XMP/EXPO, timings, SoC voltage). Start is blocked if Fill to is not 10-100%, the margin
  is below 0.5 GB, or less than 1 GB would be left to test. If other programs use up the
  memory before the phase starts, the phase fails with a note saying so.

GPU  - Resolution: render resolution, e.g. 1280x720 (also used by VRAM and PSU)
  FurMark at full load with its artifact scanner, which checks every frame for corruption.

VRAM - GB: how much video memory to fill
  The same FurMark load while filling the chosen amount of video memory with data that is
  read back every frame. Faulty or overheating video memory shows up as artifacts or as a
  driver crash or reset.
  Size is prefilled with the largest size that leaves at least 1 GB of the card's memory free.
  Choosing more asks for confirmation: data that does not fit spills into system RAM, which
  then gets tested instead. Integrated graphics have no separate video memory, so on those
  this phase mostly tests the system RAM shared with the GPU.

Storage (R) / Storage (W) - Drive: the drive to test
  DiskSpd random 64 KB reads or writes, 4 threads x 32 outstanding I/Os, on a test file of up
  to 8 GB (at most 20% of the free space). Writes use random data that cannot be compressed.
  The test file is deleted afterwards.

PSU
  y-cruncher's maximum-power tests (SFTv4, SNT, SVT) and FurMark at the same time, for the
  highest combined power draw.

Short tests run fewer y-cruncher routines
  This is the automatic schedule, used unless routines are chosen under Advanced.
  Each routine needs a minimum time to be useful: CPU and PSU 1 minute, RAM 2 minutes, and
  Core cycling 10 seconds per core (1 minute for up to 6 cores, 160 seconds for 16).
  Short phases keep only the most valuable routines that fit:
    CPU: 1 min = SFTv4 only, 2 min = SFTv4 and BKT, then Core cycling as soon as the phase
         has room for it (3 min with 6 cores, 4 min with 8, 5 min with 16), then VT3, SNT,
         SVT and N63; all seven from 7 minutes (10 with 16 cores)
    RAM: under 4 min = VT3 only (it uses all the memory chosen), 4-5 min = VT3 and FFTv4,
         6 min or more = all three
  The time is shared evenly between them. Where an even share would not go round the cores,
  Core cycling gets the time it needs and the others share the rest.
  A CPU phase with Core cycling starts with it, while the processor is still cool and its
  cores boost the highest, one core after the other. Then the all-core routines take turns
  (at most 5 minutes each, then they repeat). The dashboard, the log and the result name the
  core, as described under ADVANCED.
  The PSU phase runs its all-core routines only, as before.

End of a phase
  When the time is up, the timer shows FINISHING while the engines get a short grace period to
  exit on their own (y-cruncher 10 s, FurMark 30 s, DiskSpd up to 120 s) before being stopped.

Warnings before the run starts
  - GPU, VRAM or PSU longer than 5 minutes: FurMark is extremely heavy; confirm to continue.
  - CPU or GPU temperature sensor not assigned: the thermal kill switch cannot protect it.


ADVANCED: CHOOSING CPU AND RAM ROUTINES
---------------------------------------
The Advanced button next to CPU and RAM unfolds the phase's routines. The "i" button next to
each routine says what it loads and what it tests the most.

Automatic (default)
  The app picks the routines for the minutes set on the phase, as described above. The list
  shows which ones that is and how long each gets; it changes as you change the minutes.
  Core cycling is part of it when the phase has room for 10 seconds per core; Single core
  never is.

Custom
  Tick the routines to run and give each its own minutes. They run from top to bottom, one
  after the other, and the phase lasts as long as they add up to (its Time field then shows
  the sum and cannot be edited). Custom starts from what Automatic would run. Switching back
  to Automatic keeps the choice for later; presets save it.
  Before each routine y-cruncher allocates its memory, which takes seconds on the CPU phase
  and up to a minute for a large RAM test. That time comes out of the routine's minutes; only
  the first routine gets its full time, so the phase can end that much late.

  CPU routines            Load                              Tests the most
  ----------------------  --------------------------------  -------------------------------
  SFTv4                   vector maths in the cache         core voltage at maximum heat
                                                            and power, cooling
  BKT                     light scalar maths                high all-core clocks: undervolt
                                                            and Curve Optimizer offsets
  Core cycling            each core in turn, the rest       every core's highest boost
                          idle                              clock; finds the one bad core
  VT3                     vector maths, larger data         cores, cache and memory together
  SNT                     vector integer maths in cache     integer units at full power
  SVT                     vector maths in cache, second     full power with another
                          algorithm                         instruction mix
  N63                     vector integer maths, larger      integer units with memory
                          data                              traffic
  Single core             one core, the rest idle           that core's highest boost clock

  RAM routines
  ----------------------  --------------------------------  -------------------------------
  VT3                     fills all the memory under test   faults anywhere in the range
  FFTv4                   heaviest traffic on a few GB      timings, memory controller
  N63                     integer transform, large memory   a different access pattern

Single core and Core cycling
  All-core routines never show how a core behaves alone: with one core busy and the others
  idle, the processor raises that core to its highest clock and voltage. An undervolt or
  Curve Optimizer offset that is too aggressive for one core fails there first, and such a
  machine can pass every all-core routine.
  - Both load one hardware thread of a core with BKT (highest clock) and SFTv4 (highest
    power) in turns of up to a minute.
  - Single core keeps one core loaded for the whole time. Core: Auto is the core the
    processor ranks as its fastest; or choose a core, for example one that Core cycling
    reported.
  - Core cycling loads every core in turn for an equal share of the time, in turns of at most
    2 minutes; with more time the cores are visited again. It needs at least 10 seconds per
    core (1 minute for 6 cores, 3 minutes for 16), and Start says so when the time is too
    short. The turns are kept on the phase's clock, so a turn can come out a second or two
    shorter or longer than its share.
  - Cores (Core cycling, under Custom): which cores are gone round. The button opens a list
    with a check mark per core, and All and None; tick the cores to test and press Done (or
    click anywhere else). The button then names them ("0-2, 5", or "21 of 32" when the list
    is long). All cores are ticked to begin with.
    - Only the ticked cores are loaded and share the time, so fewer cores need less of it:
      2 cores at 10 seconds each fit in 1 minute on any processor. At least one core must be
      ticked. One ticked core is loaded for the whole time, like Single core.
    - The numbers are the processor's own, as in the logs: ticking cores 1 and 4 tests
      "core 1 (CPU 2)" and "core 4 (CPU 8)" on a processor with two threads per core.
    - A preset keeps the ticked cores by number. Loaded on a processor with fewer cores, it
      keeps the ones that exist there; if none of them do, all cores are ticked.
  - Per core (Core cycling, under Custom): how long a core is loaded before the next one
    takes over. Auto divides the time as described above. A number of seconds, 10 or more,
    sets the turn instead: the cores are gone round in turns of that length until the
    routine's time is up. 10 seconds per core for 2 minutes switches quickly and visits
    6 cores twice. Pick a suggestion from the list or type a number.
    - Every ticked core must get one turn: 6 cores at 30 seconds each need 3 minutes. The
      row shows what the settings come to ("4 cores of 6, 10s each, 3 rounds"), or what is
      missing.
    - When the time is not a whole number of rounds, the last round stops when the time is
      up, so the first cores get one turn more than the last ones.
    - A set turn is never shortened. Moving to the next core takes about a quarter of a
      second, which is added to the phase: 2 minutes of 10-second turns end about 3 seconds
      late.
  - Cores are numbered from 0 in the order Windows lists them. "core 3 (CPU 6)" is the fourth
    core, loaded on logical CPU 6 (as Task Manager numbers the logical processors).

What a run shows, with chosen routines or with Core cycling in an automatic phase
  - The dashboard names the routine under the phase title, and the core for the two
    single-core routines.
  - A routine with an error fails the phase, and the next routine still runs: the result
    says which routines failed. For Single core and Core cycling it names the cores, e.g.
    "errors while a single core was under load, on core 3 (CPU 6)", and the other cores are
    still tested.
  - A run in which y-cruncher disappears before reaching its end (its program crashed or was
    killed) fails that routine and core too, even in the last seconds of a turn:
    "y-cruncher stopped without finishing its test".
  - The phase log ends with a "Routine results" list. Each routine is a y-cruncher run of its
    own (Core cycling: one per core and turn); the log marks where each starts.
  - If the PC crashes or restarts, the next launch names the routine and the core that was
    running at that moment.
  - The certificate lists chosen routines and their minutes under the test's name, with
    Core cycling's cores and time per core when they were set ("Core cycling 2 min (cores
    1, 4; 10 s per core)"), and says that the operator chose them. An automatic phase is
    listed as before, by its name only.


WHAT FAILS A PHASE
------------------
A phase fails on any of the following. The reason is shown in the console, written to the
phase log and listed on the certificate.

  What happened                                Where to look
  -------------------------------------------  ------------------------------------------------
  y-cruncher reports a wrong result            CPU (cpu/psu phase) or RAM/memory controller
                                               (ram phase): overclock, undervolt, XMP/EXPO,
                                               voltages, cooling. With one core loaded: that
                                               core's Curve Optimizer / undervolt offset
  FurMark artifact found                       GPU core (gpu/psu) or video memory (vram):
                                               overclock, cooling, failing card
  Uncorrected WHEA hardware error in the       CPU, RAM or PCIe instability: overclock,
  event log                                    undervolt, XMP/EXPO, but also drivers or BIOS
                                               settings
  Display driver reset (TDR) during a GPU,     GPU instability, power delivery, but also the
  VRAM or PSU phase                            graphics driver
  DiskSpd reports an I/O error, or a single    Drive, cable, controller or failing media
  storage I/O takes 10 s or longer
  An engine crashes or quits early             The message gives the exit code in plain words;
                                               crashes under load usually mean instability
  Any other error line in an engine's output   The line, in red in the phase log, names the
  (error, fault, corruption, mismatch...)      problem
  Temperature above the thermal limit          Cooling. The run stops (THERMAL_ABORT)
  The PC restarts or loses power               Shown on the next launch as FAILED (System
                                               Crash), see below

If an engine keeps printing errors, the first 10 error lines per phase are listed and the rest
are counted; every one of them stays in red in the console and the phase log.

Event log monitoring
  During every phase the app checks the Windows System event log every 30 seconds and at the
  end of the phase. Each event is reported once, and only events logged after the run started
  count, even if the PC clock is wrong or changes. If the event log cannot be read, the run
  continues and the log says so, and the certificate does not claim the event log was
  monitored.

  What Windows logs falls into two groups:
  - Failures (red): an uncorrected WHEA hardware error, or a display driver reset (TDR) while
    the phase loads the GPU. These fail the phase and are listed on the certificate. They show
    the system was unstable, which can come from the hardware or from software such as
    drivers or BIOS settings.
  - Warnings worth checking (yellow): corrected WHEA errors, a TDR outside a GPU phase,
    NVIDIA/AMD driver errors, disk / NVMe / SATA errors, resets or retries, and file system
    errors. They are shown in yellow in the console and the phase log and saved under
    "warnings" in run_summary.json. They do not fail the phase, change the verdict or appear
    on the certificate: they are not evidence of a failure, only something the technician
    may want to look into, e.g. a misconfigured BIOS power setting or a flaky USB drive.
    Switch them off with "Show warnings worth checking" on the setup screen; failures are
    always checked.
  If a machine logs the same event constantly, the first 10 failures and 10 warnings per phase
  are listed with a count of the rest; see Event Viewer > Windows Logs > System for all of them.

After a crash or power loss
  On the next launch the app marks the interrupted phase FAILED (System Crash) and shows what
  Windows recorded since that phase started: blue screen code, unexpected power loss,
  uncorrected WHEA errors, followed by any warnings worth checking. A reconstructed
  run_summary.json is saved in that run's folder.
  - The app tells a Windows restart apart from the app itself being closed or killed while
    Windows kept running.


SCREENS AND WINDOWS
-------------------
Setup screen
  - Thermal settings and Assign sensors buttons (see below), with the sensor status next to them.
  - Retro / Modern: switches the look between the green terminal skin (default) and a neutral
    modern one. The choice is saved in settings.json; it cannot be changed during a run.
  - Test phases: one row per test. Switch a row on to include it; the total time is shown
    at the top of the list. Advanced (CPU and RAM) unfolds the routines, see ADVANCED.
  - Presets: save the current setup under a name (Save as), re-apply the selected preset
    (Load), Delete it, or Reset to defaults. Presets are saved in presets.json.
  - Certificate: create a PDF certificate when the run ends, logo (from Logotypes\),
    optional customer name and machine name.
  - Windows event log: "Show warnings worth checking" turns the yellow event log warnings on
    or off (see Event log monitoring). Saved in settings.json.
  - Start diagnostics.

Assign Sensors
  Links the hardware sensors found on this PC to the app's readings: CPU temperature, load,
  clock and power; GPU temperature, load, core clock, memory clock and power; RAM load;
  storage load. Saved in settings.json.
  - Each reading shows the value its sensor read at the last scan.
  - Refresh sensors re-scans the hardware.
  - Auto-assign picks a sensor for every reading again (discrete GPU before integrated,
    system drive first).
  - Install PawnIO driver runs the bundled installer. The app watches for the driver and, once
    it is running, re-scans the sensors and asks you to review the assignment again.
  - Until an assignment is approved, it is made automatically and shown for review at every
    launch. It is also shown once more on the first launch with PawnIO running if the last
    approval was made without it. Readings added by an app update are assigned automatically;
    approved ones are kept.
  - The app warns when assignments are missing, invalid or return no live data.

Thermal Settings
  The CPU and GPU temperatures at which a running test is stopped. They can only be lowered:
  the built-in ceilings (CPU 105 C, GPU 95 C) cannot be exceeded.

Dashboard (after Start diagnostics)
  - Current phase, issue indicator, time left in the phase and in the whole run, and a
    progress bar for the phase.
  - Live telemetry, one card per device, each naming the hardware its sensors read:
      CPU      temperature, load, clock, power
      GPU      temperature, load, core clock, memory clock, power
      RAM      total load
      Storage  activity
    Temperature bars turn amber within 15 C of the thermal limit and red within 5 C.
  - Live console with the engines' output; problems are highlighted.
  - Completed phases: click a finished phase to see its status, exit code, run time,
    start/finish times, command line and full log. Copy log, Open log folder, and Open engine
    log for the engine's own log (y-cruncher, FurMark).
  - Abort session stops the run; no certificate is made. Refresh reloads the completed
    phases. Back to setup is available once the run has ended.
  - At the end the verdict is shown: CERTIFIED STABLE or UNSTABLE.

High-resolution screens
  The interface follows Windows' display scaling (Settings > System > Display > Scale). To
  make it larger or smaller than that, set "ui_scaling" in settings.json (for example 1.25:
  a factor on top of Windows' scaling, 0 for none), or set the environment variable
  RWS_UI_SCALE=1.25 before starting the app.


FILES
-----
Folder layout
  RWS_StressTester.exe
  README.txt          this guide
  LICENSE.txt         license for RWS Stress Tester's own code (MIT)
  THIRD_PARTY_NOTICES.md   licenses of the bundled tools and libraries
  licenses\           third-party license texts
  settings.json       logo, certificate details, sensor assignments, thermal limits, skin,
                      event log warnings on/off, interface scale
  presets.json        saved presets
  Engines\            the test tools - do not change or remove
  Logotypes\          put certificate logos (.png, .jpg) here
  results\            one folder per run (created by the app)
  reports\            PDF certificates (created by the app)

Each run: results\<run_id>\  (run_id is the start date and time, e.g. 20261019_181729)
  run_summary.json            verdict, issues, warnings worth checking and per-phase results
  telemetry_summary.json      maximum temperatures and loads, per phase
  logs\engine_meta.json       per-phase status, exit code, times, command line, log paths
  logs\<phase>_stdout.log     the main log of each phase (engine output, stderr marked
                              [STDERR], app messages marked [APP])
  logs\<phase>_ycruncher.log  y-cruncher's own log (cpu, ram, psu)
  logs\<phase>_furmark.log    FurMark's own log (gpu, vram, psu)
  <phase> is cpu, ram, gpu, vram, storage_read, storage_write or psu.

test_state.json appears in the main folder only while a test is running; the app uses it to
detect a crash on the next launch.


TROUBLESHOOTING
---------------
The app or an engine does not start
  - Check that Engines\ is next to RWS_StressTester.exe.
  - If the package came as a ZIP, delete the folder, unblock the ZIP (Quick Start, step 1)
    and extract it again.
  - Anti-virus can flag apps built with PyInstaller; add an exclusion for this folder.

Telemetry shows nothing or Unassigned
  - Run as administrator.
  - Open Assign sensors and assign the readings. Assignments are per machine type.
  - If CPU temperature or clock sensors exist but read nothing, use Install PawnIO driver.
  - If they still read nothing after the driver is installed, the app offers to restart itself;
    if that does not help, restart Windows.

"Windows event log check unavailable" in the log
  - The run still works, but Windows-logged hardware errors are not checked. Run as
    administrator; if it persists, check those errors manually in Event Viewer.

A phase failed
  - Open it under Completed phases; the reasons are listed at the top of the log viewer
    and in the [APP] lines at the end of the log.
  - Use the table in WHAT FAILS A PHASE to see where to look.

No PDF or no logo on it
  - Check that "Create PDF certificate" is ticked.
  - Re-select the logo with Browse if the file was moved.
  - Aborted runs never produce a certificate.

Logs or reports are not saved
  - The folder must be writable. Do not run it from a read-only location such as a
    write-protected USB stick or a protected system folder.


LICENSES
--------
RWS Stress Tester's own code is released under the MIT License (LICENSE.txt). The bundled
tools keep their own licenses, which are listed in THIRD_PARTY_NOTICES.md:
  y-cruncher            free for non-commercial use; commercial use needs the developer's
                        permission (http://www.numberworld.org/y-cruncher/license.html)
  FurMark 2             freeware by Geeks3D (https://www.geeks3d.com/furmark/)
  DiskSpd               Microsoft Software License Terms (Engines\DiskSpd\EULA)
  LibreHardwareMonitor  Mozilla Public License 2.0
  PawnIO                GNU GPL 2.0 or later
