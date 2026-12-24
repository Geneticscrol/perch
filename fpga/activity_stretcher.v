// Optional activity stretcher for the Shrike-Fi FPGA LED (Renesas SLG47910).
// The radio path does not enter the fabric. A rising edge on `activity`
// holds `led` high for STRETCH_MS milliseconds (default 200 ms at 50 MHz)
// so a short MCU strobe on ESP32 GPIO14 is visible on FPGA GPIO16.
//
// 1120 LUTs is far more than this needs. Do not grow it into a parser.

module activity_stretcher #(
    parameter integer CLK_HZ     = 50_000_000,
    parameter integer STRETCH_MS = 200
) (
    input  wire clk,
    input  wire rst_n,
    input  wire activity,
    output reg  led
);
    // Verilog-2001 constant clog2 (minimum width 1 bit).
    function integer clog2;
        input integer value;
        integer v;
        begin
            v = value - 1;
            clog2 = 0;
            while (v > 0) begin
                v = v >> 1;
                clog2 = clog2 + 1;
            end
            if (clog2 == 0) begin
                clog2 = 1;
            end
        end
    endfunction

    // Overflow-safe 32-bit cycle calculation: (50_000_000 * 200) would overflow
    // signed 32-bit integer, so split into kHz quotient + remainder terms.
    localparam integer STRETCH_CYCLES =
        ((CLK_HZ > 0) && (STRETCH_MS > 0)) ?
        (((CLK_HZ / 1000) * STRETCH_MS) + (((CLK_HZ % 1000) * STRETCH_MS) / 1000)) : 0;

    localparam integer HOLD_MAX = (STRETCH_CYCLES > 1) ? (STRETCH_CYCLES - 1) : 1;
    localparam integer CNT_W    = clog2(HOLD_MAX + 1);
    localparam [CNT_W-1:0] HOLD_INIT =
        (STRETCH_CYCLES > 0) ? (STRETCH_CYCLES - 1) : 0;
    localparam [CNT_W-1:0] HOLD_ZERO = {CNT_W{1'b0}};

    // 2-FF metastability synchronizer + 1-cycle edge history
    reg act_s0;
    reg act_s1;
    reg act_prev;
    reg [CNT_W-1:0] hold;

    wire act_rise;
    assign act_rise = act_s1 & ~act_prev;

    always @(posedge clk or negedge rst_n) begin
        if (!rst_n) begin
            act_s0   <= 1'b0;
            act_s1   <= 1'b0;
            act_prev <= 1'b0;
            hold     <= HOLD_ZERO;
            led      <= 1'b0;
        end else begin
            act_s0   <= activity;
            act_s1   <= act_s0;
            act_prev <= act_s1;

            if (STRETCH_CYCLES <= 0) begin
                hold <= HOLD_ZERO;
                led  <= 1'b0;
            end else if (act_rise) begin
                hold <= HOLD_INIT;
                led  <= 1'b1;
            end else if (hold != HOLD_ZERO) begin
                hold <= hold - 1'b1;
                led  <= 1'b1;
            end else begin
                led  <= 1'b0;
            end
        end
    end
endmodule
