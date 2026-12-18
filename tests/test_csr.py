# SPDX-License-Identifier: BSD-3-Clause
"""CSR catalogue + decoder tests (pure functions, no hardware)."""

from arvern_debug.csr import (
    CSRS,
    decode,
    decode_mcause,
    decode_misa,
    decode_mstatus,
    misa_fields,
    mimpid_fields,
    marv_cfg_fields,
)


def test_csrs_unique_and_named():
    addrs = [a for a, _ in CSRS]
    assert len(addrs) == len(set(addrs))          # no duplicate addresses
    assert all(0 <= a <= 0xFFF for a, _ in CSRS)  # valid 12-bit CSR space
    names = dict((a, n) for a, n in CSRS)
    assert names[0x300] == "mstatus" and names[0x342] == "mcause"


def test_decode_mcause():
    assert decode_mcause(2) == "exception: illegal instruction"
    assert decode_mcause(3) == "exception: breakpoint"
    assert decode_mcause(0x80000007) == "interrupt: machine timer"
    assert decode_mcause(0x8000000B) == "interrupt: machine external"
    assert "code 42" in decode_mcause(42)          # unknown exception code


def test_decode_misa():
    # RV32 with I, M, C set: bits 8 (I), 12 (M), 2 (C), MXL=1 (bits 31:30)
    v = (1 << 30) | (1 << 8) | (1 << 12) | (1 << 2)
    assert decode_misa(v) == "RV32CIM"
    assert decode_misa(0) == ""


def test_decode_mstatus_fields():
    # MIE (bit3) and MPP=M (bits 12:11 = 0b11)
    s = decode_mstatus((1 << 3) | (3 << 11))
    assert "MIE=1" in s and "MPP=M" in s and "MPIE=0" in s


def test_misa_fields_verbose():
    f = dict(misa_fields((1 << 30) | (1 << 4) | (1 << 12) | (1 << 2)))  # RV32E + M + C
    assert f["Base width (MXL)"].startswith("RV32")
    assert f["Base ISA"].startswith("E")
    assert "M (mul/div)" in f["Extensions"] and "C (compressed)" in f["Extensions"]
    assert dict(misa_fields(None))["misa"] == "n/a"


def test_mimpid_fields_version_only():
    # mimpid is now {major, minor, patch, reserved}, one byte each.
    v = (1 << 24) | (2 << 16) | (3 << 8)
    f = dict(mimpid_fields(v))
    assert f["RTL version"] == "v1.2.3"
    assert len(f) == 1                      # nothing but the version
    assert dict(mimpid_fields(None))["mimpid"] == "n/a"


def test_marv_cfg_fields_aRVern_config():
    # The sim default build: 0x0447_143f
    f = dict(marv_cfg_fields(0x0447143F))
    assert f["C extension"] == "Zca+Zcb+Zcmp+Zcmt"
    assert f["B extension"] == "Zbb+Zba+Zbs+Zbc"
    assert f["Multiplier"] == "single-cycle"
    assert f["Divider"] == "radix-2 (33 cyc)"
    assert f["Zihpm counters"] == "1"
    assert f["Sdtrig triggers"] == "4"
    assert f["PMP"] == "none"
    assert f["Single Cycle Branch"] == "True"
    assert f["Reset"] == "asynchronous"
    assert f["Zicntr"] == "yes"
    assert f["S+U modes"] == "yes"
    assert f["External debug"] == "yes"
    assert f["Custom CSR"] == "yes"
    assert f["Cache sideband"] == "no"


def test_marv_cfg_cache_sideband():
    # Core 1.1.0 default build with CACHE_IF_EN=1: marv_cfg[28] set, nothing else moves.
    f = dict(marv_cfg_fields(0x144714FF))
    assert f["Cache sideband"] == "yes"
    assert f["C extension"] == "Zca+Zcb+Zcmp+Zcmt"
    assert f["PMP"] == "16 entries + Smepmp"
    assert dict(marv_cfg_fields(0x044714FF))["Cache sideband"] == "no"


def test_marv_cfg_distinguishes_zbc():
    # B_EXTENSION 3 vs 4 were indistinguishable in the old mimpid packing.
    b3 = dict(marv_cfg_fields(0x0437143F))["B extension"]
    b4 = dict(marv_cfg_fields(0x0447143F))["B extension"]
    assert b3 == "Zbb+Zba+Zbs"
    assert b4 == "Zbb+Zba+Zbs+Zbc"
    assert b3 != b4
    assert dict(marv_cfg_fields(None))["marv_cfg"] == "n/a"


def test_decode_dispatch():
    assert decode(0x342, 2) == "exception: illegal instruction"
    assert decode(0x301, (1 << 30) | (1 << 8)) == "RV32I"
    assert decode(0x340, 0x20000000) == ""   # mscratch: no special decode
    assert decode(0x305, 0x20000001) == "vectored"
    assert decode(0x300, None) == ""          # unreadable -> empty


def test_marv_cfg_de0_nano_soc_build():
    """The DE0-Nano-SoC reference build (marv_cfg = 0x0440_0246), field by field."""
    from arvern_debug.csr import marv_cfg_fields
    f = dict(marv_cfg_fields(0x04400246))
    assert f["C extension"] == "Zca+Zcb+Zcmp+Zcmt"
    assert f["B extension"] == "Zbb+Zba+Zbs+Zbc"
    assert f["Multiplier"] == "none" and f["Divider"] == "none"
    assert f["Zihpm counters"] == "0"
    assert f["Sdtrig triggers"] == "2"
    assert f["PMP"] == "4 entries + Smepmp"
    assert f["Single Cycle Branch"] == "False"
    assert f["Reset"] == "synchronous"
    assert f["Zicntr"] == "no" and f["S+U modes"] == "yes"
    assert f["External debug"] == "yes" and f["Custom CSR"] == "no"


def test_marv_cfg_pmp_encoding():
    """marv_cfg[7:6]: 0 = none, 1 = 4, 2 = 8, 3 = 16 writable PMP entries."""
    from arvern_debug.csr import marv_cfg_fields
    got = [dict(marv_cfg_fields(v << 6))["PMP"] for v in range(4)]
    assert got == ["none", "4 entries + Smepmp", "8 entries + Smepmp", "16 entries + Smepmp"]


def test_id_text_names_arvern_identities():
    from arvern_debug.csr import id_text, decode
    assert id_text("mvendorid", 0x8FB) == "0x000008fb (Arvern Silicon)"
    assert id_text("marchid", 0x36) == "0x00000036 (aRVern)"
    assert id_text("mvendorid", 0) == "0x00000000"
    assert id_text("marchid", None) == "n/a"
    # DE0-Nano-SoC IDCODE: version 0, part 0x8000, mfg [11:1] = 0x0FB, bit 0 = 1
    assert id_text("idcode", 0x080001F7) == "0x080001f7 (Arvern Silicon)"
    assert id_text("idcode", 0x4BA00477) == "0x4ba00477"      # Arm CoreSight
    assert decode(0xF11, 0x8FB) == "Arvern Silicon"
    assert decode(0xF12, 0x36) == "aRVern"
    assert decode(0xF12, 0x37) == ""


def test_csr_sections_cover_the_aRVern_specific_registers():
    from arvern_debug.csr import CSR_SECTIONS, READ_ONLY_CSRS
    names = {n for _t, entries in CSR_SECTIONS for _a, n in entries}
    for n in ("mstatush", "menvcfgh", "mtval2", "mnepc", "mncause", "mnstatus",
              "marv_epc", "marv_eaddr", "marv_estat", "marv_ctl", "marv_nmvec",
              "reset_vector", "marv_cfg", "mseccfg", "pmpcfg0", "pmpaddr15",
              "tselect", "tdata1", "dcsr", "mhpmcounter10h", "mhpmevent3", "satp"):
        assert n in names, n
    assert READ_ONLY_CSRS <= {a for a, _ in CSRS}


def test_csr_in_build_trims_pmp_and_hpm_slots():
    from arvern_debug.csr import csr_in_build
    fpga = 0x04400246                          # PMP 4, Zihpm 0
    assert csr_in_build(0x3B3, fpga) and not csr_in_build(0x3B4, fpga)
    assert csr_in_build(0x3A0, fpga) and not csr_in_build(0x3A1, fpga)
    assert not csr_in_build(0xB03, fpga) and not csr_in_build(0x323, fpga)
    assert csr_in_build(0x320, fpga)           # mcountinhibit: judged by its read
    hpm2_pmp16 = (2 << 12) | (3 << 6)
    assert csr_in_build(0xB84, hpm2_pmp16) and not csr_in_build(0xB85, hpm2_pmp16)
    assert csr_in_build(0x3A3, hpm2_pmp16) and csr_in_build(0x3BF, hpm2_pmp16)
    assert csr_in_build(0x3BF, None)           # unknown build: keep


def test_decode_new_csrs():
    assert decode(0x310, 1 << 10) == "MDT=1"
    assert decode(0x31A, 1 << 27) == "DTE=1"
    assert decode(0x742, 0x80000003) == "RNMI: data-bus error"
    assert decode(0x742, 0x80000002) == "RNMI: nmi pin"
    assert decode(0x742, 2) == "double trap: illegal instruction"
    assert decode(0x744, (3 << 11) | 8) == "NMIE=1 MNPP=M"
    assert decode(0x7FE, 0b1101) == "valid overrun restartable"
    assert decode(0x7FF, 0x7) == "irqkill_muldiv irqkill_uop livelock_prot"
    assert decode(0x304, (1 << 7) | (1 << 11) | (1 << 17)) == "MTI MEI platform 1"
    assert decode(0x320, 0b101) == "CY IR"
    assert decode(0x34B, 2) == "illegal instruction"
    # pmpcfg0: entry0 NAPOT RWX locked, entry1 TOR R, entries 2/3 off
    assert decode(0x3A0, 0x09 << 8 | 0x9F) == "NAPOT:RWXL TOR:R-- OFF:--- OFF:---"
    assert decode(0x747, 0b011) == "MML MMWP"
    assert decode(0x7B0, (4 << 28) | (1 << 15) | (3 << 6) | 3) == "cause=haltreq prv=M ebreakm"
    assert decode(0x7A1, (6 << 28) | (1 << 12) | (1 << 6) | (1 << 2)) == "mcontrol6 X M -> enter debug"
    assert decode(0x7A1, 0) == "no trigger"
    assert decode(0x7A5, 1 << 3) == "MTE=1 MPTE=0"


def test_cause_zero_reads_as_reset_value():
    assert decode(0x142, 0).startswith("0: no trap since reset")
    assert decode(0x342, 0).startswith("0: no trap since reset")
    assert decode_mcause(0) == "exception: instruction address misaligned"


def test_decode_mimpid_version():
    assert decode(0xF13, 0x01000000) == "v1.0.0"
    assert decode(0xF13, 0x01020300) == "v1.2.3"
    assert decode(0xF13, 0) == ""
