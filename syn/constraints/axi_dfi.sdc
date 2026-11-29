# axi_dfi.sdc — timing constraints for axi4_to_dfi_bridge (AXI4 -> DFI/DDR).
# T0/T2 collateral (tapeout-readiness program). Run on OpenSTA (pathfind) or
# PrimeTime (sign-off) against a target liberty — neither exists in this workspace.
#
# TWO asynchronous clock domains (unlike the single-clock siblings): the AXI side
# (axi_aclk/axi_aresetn) and the DFI/DRAM side (dfi_clk/dfi_rst_n). All crossings go
# through async_fifo_gray / cdc_sync (proven by `make cdc`), so the two clocks are a
# false-path (asynchronous) group — NOT timed against each other.

set AXI_PERIOD 2.5 ;# 400 MHz placeholder
set DFI_PERIOD 1.25 ;# 800 MHz placeholder (DFI typically runs faster)
create_clock -name axi_aclk -period $AXI_PERIOD [get_ports axi_aclk]
create_clock -name dfi_clk  -period $DFI_PERIOD [get_ports dfi_clk]

# The two domains are asynchronous — cut timing between them (the CDC synchronizers
# handle metastability; `make cdc` proves no crossing bypasses one).
set_clock_groups -asynchronous -group {axi_aclk} -group {dfi_clk}

# Asynchronous active-low resets: not setup/hold timing paths.
set_false_path -from [get_ports axi_aresetn]
set_false_path -from [get_ports dfi_rst_n]

# I/O budgets, per true launch/capture domain (from the RTL: s_axi_* through the frontend's axi_aclk side, dfi_* through dfi_adapter on dfi_clk). With asynchronous clock groups, a
# port budgeted on the other domain's clock is effectively unconstrained, so this split matters.
# all_except: PrimeTime has remove_from_collection, OpenSTA (LibreLane/OpenROAD) has
# delete_from_list.
proc all_except {coll excl} {
  if {[llength [info commands remove_from_collection]]} { return [remove_from_collection $coll $excl] }
  return [delete_from_list $coll $excl]
}
set dfi_clk_in  [get_ports {dfi_ctrlupd_ack dfi_phyupd_ack dfi_lp_ctrl_ack dfi_init_complete dfi_rddata dfi_rddata_valid}]
set dfi_clk_out [get_ports {dfi_ctrlupd_req dfi_phyupd_req dfi_lp_ctrl_req dfi_init_start dfi_address dfi_bank dfi_ras_n dfi_cas_n dfi_we_n dfi_cs_n dfi_odt dfi_cke dfi_act_n dfi_wrdata dfi_wrdata_mask dfi_wrdata_en dfi_rddata_en}]
set axi_aclk_in  [all_except [all_except [all_inputs] [get_ports {axi_aclk axi_aresetn dfi_clk dfi_rst_n}]] $dfi_clk_in]
set axi_aclk_out [all_except [all_outputs] $dfi_clk_out]
set_input_delay  -clock axi_aclk [expr {0.40*$AXI_PERIOD}] $axi_aclk_in
set_output_delay -clock axi_aclk [expr {0.40*$AXI_PERIOD}] $axi_aclk_out
set_input_delay  -clock dfi_clk [expr {0.40*$DFI_PERIOD}] $dfi_clk_in
set_output_delay -clock dfi_clk [expr {0.40*$DFI_PERIOD}] $dfi_clk_out
