// Self-checking testbench for activity_stretcher.v
// Compile & run (emit .vvp to a temp directory to keep the repo clean):
//   iverilog -Wall -o /tmp/tb_activity_stretcher.vvp fpga/activity_stretcher.v fpga/tb_activity_stretcher.v
//   vvp /tmp/tb_activity_stretcher.vvp

module tb_activity_stretcher;
    localparam integer CLK_PERIOD = 20;  // 50 MHz simulation clock (20 time units)
    localparam integer SCALED_CYCLES = 20;

    reg clk;
    reg rst_n;
    reg activity;
    reg act_default;

    wire led_scaled;
    wire led_default;
    wire led_one;
    wire led_zero;

    integer pass_count;
    integer fail_count;
    integer cycle_cnt;
    integer i;
    reg glitch_seen;

    // 1. Fast-sim scaled DUT: 10 kHz * 2 ms = 20 cycles
    activity_stretcher #(
        .CLK_HZ(10_000),
        .STRETCH_MS(2)
    ) dut_scaled (
        .clk(clk),
        .rst_n(rst_n),
        .activity(activity),
        .led(led_scaled)
    );

    // 2. Default-parameter DUT: 50 MHz * 200 ms = 10_000_000 cycles (CNT_W=24)
    activity_stretcher dut_default (
        .clk(clk),
        .rst_n(rst_n),
        .activity(act_default),
        .led(led_default)
    );

    // 3. Minimum 1-cycle boundary DUT: 1 kHz * 1 ms = 1 cycle
    activity_stretcher #(
        .CLK_HZ(1_000),
        .STRETCH_MS(1)
    ) dut_one (
        .clk(clk),
        .rst_n(rst_n),
        .activity(activity),
        .led(led_one)
    );

    // 4. Zero-cycle boundary DUT: 1 kHz * 0 ms = 0 cycles
    activity_stretcher #(
        .CLK_HZ(1_000),
        .STRETCH_MS(0)
    ) dut_zero (
        .clk(clk),
        .rst_n(rst_n),
        .activity(activity),
        .led(led_zero)
    );

`ifdef DUMP_VCD
    initial begin
        $dumpfile("tb_activity_stretcher.vcd");
        $dumpvars(0, tb_activity_stretcher);
    end
`endif

    // 50 MHz clock
    initial begin
        clk = 1'b0;
        forever #(CLK_PERIOD / 2) clk = ~clk;
    end

    // Safety timeout watchdog
    initial begin
        #500_000;
        $display("FAIL: simulation timeout");
        $fatal(1, "Simulation timed out");
    end

    task check_cond;
        input cond;
        input [8*80-1:0] label;
        begin
            if (cond === 1'b1) begin
                pass_count = pass_count + 1;
            end else begin
                fail_count = fail_count + 1;
                $display("FAIL [%0t]: %0s", $time, label);
            end
        end
    endtask

    // Emit an async pulse misaligned (+3) after posedge clk, wider than 1 period
    task pulse_activity_async;
        begin
            @(posedge clk);
            #3;
            activity = 1'b1;
            #(CLK_PERIOD + 8);  // 28 = 1.4 * CLK_PERIOD
            activity = 1'b0;
        end
    endtask

    task pulse_default_async;
        begin
            @(posedge clk);
            #3;
            act_default = 1'b1;
            #(CLK_PERIOD + 8);
            act_default = 1'b0;
        end
    endtask

    initial begin
        pass_count  = 0;
        fail_count  = 0;
        rst_n       = 1'b0;
        activity    = 1'b0;
        act_default = 1'b0;

        // ------------------------------------------------------------------
        // Test A: Elaboration parameter math across all 4 DUTs
        // ------------------------------------------------------------------
        check_cond(dut_scaled.STRETCH_CYCLES === 20, "param: scaled STRETCH_CYCLES == 20");
        check_cond(dut_scaled.CNT_W === 5, "param: scaled CNT_W == 5");
        check_cond(dut_scaled.HOLD_INIT === 5'd19, "param: scaled HOLD_INIT == 19");

        check_cond(dut_default.STRETCH_CYCLES === 10_000_000, "param: default STRETCH_CYCLES == 10_000_000");
        check_cond(dut_default.CNT_W === 24, "param: default CNT_W == 24");
        check_cond(dut_default.HOLD_INIT === 24'd9_999_999, "param: default HOLD_INIT == 9_999_999");

        check_cond(dut_one.STRETCH_CYCLES === 1, "param: one STRETCH_CYCLES == 1");
        check_cond(dut_one.CNT_W === 1, "param: one CNT_W == 1");
        check_cond(dut_one.HOLD_INIT === 1'd0, "param: one HOLD_INIT == 0");

        check_cond(dut_zero.STRETCH_CYCLES === 0, "param: zero STRETCH_CYCLES == 0");
        check_cond(dut_zero.CNT_W === 1, "param: zero CNT_W == 1");
        check_cond(dut_zero.HOLD_INIT === 1'd0, "param: zero HOLD_INIT == 0");

        // ------------------------------------------------------------------
        // Test B: Active-low reset (no X/Z) & clean release
        // ------------------------------------------------------------------
        #1;
        check_cond(led_scaled  === 1'b0, "reset t=1: led_scaled === 0");
        check_cond(led_default === 1'b0, "reset t=1: led_default === 0");
        check_cond(led_one     === 1'b0, "reset t=1: led_one === 0");
        check_cond(led_zero    === 1'b0, "reset t=1: led_zero === 0");

        // Even if activity pulses while rst_n=0, outputs remain 0
        @(posedge clk);
        activity = 1'b1;
        act_default = 1'b1;
        repeat (3) @(posedge clk);
        #1;
        check_cond(led_scaled  === 1'b0, "reset active high input: led_scaled === 0");
        check_cond(led_default === 1'b0, "reset active high input: led_default === 0");

        @(negedge clk);
        activity = 1'b0;
        act_default = 1'b0;
        repeat (2) @(posedge clk);

        @(negedge clk);
        rst_n = 1'b1;
        repeat (4) @(posedge clk);
        #1;
        check_cond(led_scaled  === 1'b0, "post-reset idle: led_scaled === 0");
        check_cond(led_default === 1'b0, "post-reset idle: led_default === 0");
        check_cond(led_one     === 1'b0, "post-reset idle: led_one === 0");
        check_cond(led_zero    === 1'b0, "post-reset idle: led_zero === 0");

        // ------------------------------------------------------------------
        // Test C: Async short-pulse capture, 2-FF latency, exact duration
        // ------------------------------------------------------------------
        @(posedge clk);
        #3;
        activity = 1'b1;
        #(CLK_PERIOD + 8);
        activity = 1'b0;

        // Wait for stage-1 synchronizer capture (act_s0 == 1) after NBA
        while (dut_scaled.act_s0 !== 1'b1) begin
            @(posedge clk);
            #1;
        end
        // Stage 1 captured: led must still be 0 (2-FF + registered output latency)
        check_cond(led_scaled === 1'b0, "2-FF latency stage 1: led_scaled still 0");
        @(posedge clk);
        #1;
        // Stage 2 captured (act_s1 == 1, act_rise == 1): led still 0 before output edge
        check_cond(dut_scaled.act_s1 === 1'b1, "2-FF latency stage 2: act_s1 == 1");
        check_cond(dut_scaled.act_rise === 1'b1, "2-FF latency stage 2: act_rise == 1");
        check_cond(led_scaled === 1'b0, "2-FF latency stage 2: led_scaled still 0");

        // Next posedge clk latches led=1 and starts exact 20-cycle hold
        @(posedge clk);
        #1;
        check_cond(led_scaled === 1'b1, "stretch start: led_scaled == 1");
        check_cond(dut_scaled.hold === 5'd19, "stretch start: hold == 19");
        check_cond(led_one === 1'b1, "1-cycle DUT: led_one == 1 on cycle 1");
        check_cond(led_zero === 1'b0, "0-cycle DUT: led_zero == 0 on cycle 1");

        // Check dut_one drops after exactly 1 cycle and dut_zero stays 0
        cycle_cnt = 1;
        glitch_seen = 1'b0;
        for (i = 2; i <= SCALED_CYCLES; i = i + 1) begin
            @(posedge clk);
            #1;
            if (i == 2) begin
                check_cond(led_one === 1'b0, "1-cycle DUT: led_one drops to 0 on cycle 2");
            end
            if (led_zero !== 1'b0) begin
                glitch_seen = 1'b1;
            end
            if (led_scaled === 1'b1) begin
                cycle_cnt = cycle_cnt + 1;
            end
        end
        check_cond(glitch_seen === 1'b0, "0-cycle DUT: led_zero never went high");
        check_cond(cycle_cnt === SCALED_CYCLES, "scaled DUT: led stayed high for exact 20 cycles");
        check_cond(dut_scaled.hold === 5'd0, "scaled DUT: hold == 0 on cycle 20");

        @(posedge clk);
        #1;
        check_cond(led_scaled === 1'b0, "scaled DUT: led drops to 0 on cycle 21");

        // Verify default 50 MHz / 200 ms DUT loads 9_999_999 and decrements to 9_999_998
        pulse_default_async();
        while (led_default !== 1'b1) begin
            @(posedge clk);
            #1;
        end
        check_cond(dut_default.hold === 24'd9_999_999, "default DUT: hold loads 9_999_999");
        @(posedge clk);
        #1;
        check_cond(led_default === 1'b1, "default DUT: led remains 1 on cycle 2");
        check_cond(dut_default.hold === 24'd9_999_998, "default DUT: hold decrements to 9_999_998");

        // ------------------------------------------------------------------
        // Test D1: Mid-stretch re-trigger (10 cycles in, zero off-glitch)
        // ------------------------------------------------------------------
        pulse_activity_async();
        while (led_scaled !== 1'b1) begin
            @(posedge clk);
            #1;
        end
        repeat (9) @(posedge clk);
        #1;
        check_cond(led_scaled === 1'b1, "mid-stretch pre-retrigger: led_scaled == 1");

        // Fire second async pulse mid-stretch and monitor every cycle until new act_rise
        @(posedge clk);
        #3;
        activity = 1'b1;
        #(CLK_PERIOD + 8);
        activity = 1'b0;

        glitch_seen = 1'b0;
        while (dut_scaled.act_rise !== 1'b1) begin
            @(posedge clk);
            #1;
            if (led_scaled !== 1'b1) glitch_seen = 1'b1;
        end
        // Edge that consumes act_rise reloads hold=19
        @(posedge clk);
        #1;
        if (led_scaled !== 1'b1) glitch_seen = 1'b1;
        check_cond(glitch_seen === 1'b0, "mid-stretch retrigger: zero off-glitch");
        check_cond(dut_scaled.hold === 5'd19, "mid-stretch retrigger: hold reloaded to 19");

        cycle_cnt = 1;
        for (i = 2; i <= SCALED_CYCLES; i = i + 1) begin
            @(posedge clk);
            #1;
            if (led_scaled === 1'b1) cycle_cnt = cycle_cnt + 1;
        end
        check_cond(cycle_cnt === SCALED_CYCLES, "mid-stretch retrigger: full 20 cycles after reload");
        @(posedge clk);
        #1;
        check_cond(led_scaled === 1'b0, "mid-stretch retrigger: drops to 0 after 20 cycles");

        // ------------------------------------------------------------------
        // Test D2: Final-cycle boundary re-trigger (act_rise while hold == 0 & led == 1)
        // ------------------------------------------------------------------
        pulse_activity_async();
        while (led_scaled !== 1'b1) begin
            @(posedge clk);
            #1;
        end
        // Wait until hold == 2 (2 cycles before hold == 0) after NBA so 2-FF sync aligns act_rise with hold == 0
        while (dut_scaled.hold !== 5'd2) begin
            @(posedge clk);
            #1;
        end
        #2;  // +3 after posedge clk
        activity = 1'b1;
        #(CLK_PERIOD + 8);
        activity = 1'b0;

        // Wait until hold == 0 while led == 1 and verify act_rise == 1 on that exact final cycle
        while (dut_scaled.hold !== 5'd0) begin
            @(posedge clk);
            #1;
        end
        check_cond(led_scaled === 1'b1, "boundary retrigger: led == 1 on final cycle (hold == 0)");
        check_cond(dut_scaled.act_rise === 1'b1, "boundary retrigger: act_rise == 1 on final cycle (hold == 0)");

        // Next edge must keep led == 1 (no 1-cycle dip!) and reload hold == 19
        @(posedge clk);
        #1;
        check_cond(led_scaled === 1'b1, "boundary retrigger: zero off-glitch across hold==0 boundary");
        check_cond(dut_scaled.hold === 5'd19, "boundary retrigger: hold reloaded to 19");

        cycle_cnt = 1;
        for (i = 2; i <= SCALED_CYCLES; i = i + 1) begin
            @(posedge clk);
            #1;
            if (led_scaled === 1'b1) cycle_cnt = cycle_cnt + 1;
        end
        check_cond(cycle_cnt === SCALED_CYCLES, "boundary retrigger: full 20 cycles after reload");
        @(posedge clk);
        #1;
        check_cond(led_scaled === 1'b0, "boundary retrigger: drops to 0 after 20 cycles");

        // ------------------------------------------------------------------
        // Test E: Sustained high activity & falling edge do not extend or re-trigger
        // ------------------------------------------------------------------
        @(posedge clk);
        #3;
        activity = 1'b1;
        while (led_scaled !== 1'b1) begin
            @(posedge clk);
            #1;
        end

        cycle_cnt = 1;
        for (i = 2; i <= SCALED_CYCLES; i = i + 1) begin
            @(posedge clk);
            #1;
            if (led_scaled === 1'b1) cycle_cnt = cycle_cnt + 1;
        end
        check_cond(cycle_cnt === SCALED_CYCLES, "sustained high: led high for exact 20 cycles");

        glitch_seen = 1'b0;
        for (i = 0; i < 15; i = i + 1) begin
            @(posedge clk);
            #1;
            if (led_scaled !== 1'b0) glitch_seen = 1'b1;
        end
        check_cond(glitch_seen === 1'b0, "sustained high: led stays 0 while activity remains 1");

        // Falling edge (1 -> 0) must not trigger
        #3;
        activity = 1'b0;
        glitch_seen = 1'b0;
        for (i = 0; i < 10; i = i + 1) begin
            @(posedge clk);
            #1;
            if (led_scaled !== 1'b0) glitch_seen = 1'b1;
        end
        check_cond(glitch_seen === 1'b0, "falling edge: 1->0 does not re-trigger");

        // ------------------------------------------------------------------
        // Test F: Mid-stretch async rst_n = 0 clears led immediately before next clk
        // ------------------------------------------------------------------
        pulse_activity_async();
        while (led_scaled !== 1'b1) begin
            @(posedge clk);
            #1;
        end
        repeat (5) @(posedge clk);
        #1;
        check_cond(led_scaled === 1'b1, "pre-async-reset: led_scaled == 1");
        check_cond(led_default === 1'b1, "pre-async-reset: led_default == 1");

        // Assert rst_n=0 mid-cycle (before next posedge clk)
        #3;
        rst_n = 1'b0;
        #1;
        check_cond(led_scaled === 1'b0, "mid-stretch async reset: led_scaled clears before next clk");
        check_cond(led_default === 1'b0, "mid-stretch async reset: led_default clears before next clk");
        check_cond(dut_scaled.hold === 5'd0, "mid-stretch async reset: scaled hold clears to 0");
        check_cond(dut_default.hold === 24'd0, "mid-stretch async reset: default hold clears to 0");

        @(negedge clk);
        rst_n = 1'b1;
        repeat (5) @(posedge clk);
        #1;
        check_cond(led_scaled === 1'b0, "post-async-reset release: led_scaled stays 0");
        check_cond(led_default === 1'b0, "post-async-reset release: led_default stays 0");

        // ------------------------------------------------------------------
        // Summary
        // ------------------------------------------------------------------
        $display("SUMMARY: pass=%0d fail=%0d", pass_count, fail_count);
        if (fail_count != 0) begin
            $fatal(1, "tb_activity_stretcher failed (%0d failures)", fail_count);
        end
        $display("PASS: all tb_activity_stretcher checks passed");
        $finish;
    end
endmodule
