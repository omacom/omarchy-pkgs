# acer-aspire-14-ai-firmware

Audio DSP, compute DSP, GPU and video firmware for the Acer Aspire 14 AI (A14-11M), from Acer's Windows driver download and Qualcomm's Purwa Iris video firmware (`dell-2chk7.exe`, matching `acer-aspire-16-ai-firmware`).

## Source

- [Qualcomm Base Driver 0.9100.1 for the A14-11M](https://global-download.acer.com/GDFiles/Driver/Base%20Driver/Base%20Driver_Qualcomm_0.9100.1_W11ARM64_A.zip?acerid=639237639394999800&Step1=&Step2=&Step3=ASPIRE%20A14-11M&OS=ALL&LC=en&BC=ACER&SC=PA_6), SHA-256 `fed4d588c12caee23bc0a733a41232227cc329fa0e408be14522cadbd777312b`.
- [Qualcomm Adreno X1-85/X1-45 Graphics Driver 2CHK7](https://dl.dell.com/FOLDER14982355M/1/Qualcomm-Adreno-X1-85-X1-45-Graphics-Driver_2CHK7_WINARM64_31.0.170.0_A11.EXE), SHA-256 `c6daba34013c69cc7331dfd3d1be7eb10e8765f0d082ed1091e9dad8d46f4191`.
- [MultiMedia driver 31.0.152.0 for the A14-11M](https://global-download.acer.com/GDFiles/Driver/Base%20Driver/Base%20Driver_Qualcomm_31.0.152.0_W11ARM64_A.zip?acerid=639237637552439111&Step1=&Step2=&Step3=ASPIRE%20A14-11M&OS=ALL&LC=en&BC=ACER&SC=PA_6), SHA-256 `fe25905fe9b011bb6f924961d9caa03db9af85246bd0c9cff7bed8efa7cea7ea`.

Are we ARM yet firmware upload reference: `FW-9NJCTYKK4T`.

## Retirement

Drop this package once linux-firmware ships the Acer Aspire 14 AI firmware files.
