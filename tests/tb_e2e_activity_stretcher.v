// Independent opaque-box self-checking Verilog-2012 testbench for fpga/activity_stretcher.v
// Validates Interface Contract #4 (CLK_HZ, STRETCH_MS, clk, rst_n, activity, led).

module tb_e2e_activity_stretcher;
    localparam integer CLK_PERIOD     = 20;
    localparam integer SIM_CLK_HZ     = 1_000;
    localparam integer SIM_STRETCH_MS = 20;
    localparam integer EXPECTED_CYC   = 20;

    reg  clk;
    reg  rst_n;
    reg  activity;
    wire led;

    integer cyc;
    integer high_cycles;
    reg     glitch_low;

    activity_stretcher #(
        .CLK_HZ(SIM_CLK_HZ),
        .STRETCH_MS(SIM_STRETCH_MS)
    ) dut (
        .clk(clk),
        .rst_n(rst_n),
        .activity(activity),
        .led(led)
    );

    initial begin
        clk = 1'b0;
        forever #(CLK_PERIOD / 2) clk = ~clk;
    end

    // Watchdog timeout
    initial begin
        #200_000;
        $fatal(1, "FAIL: tb_e2e_activity_stretcher watchdog timeout");
    end

    task fail_msg;
        input [8*96-1:0] msg;
        begin
            $display("FAIL [%0t ns]: %0s", $time, msg);
            $fatal(1, "E2E FPGA testbench assertion failed");
        end
    endtask

    initial begin
        rst_n    = 1'b0;
        activity = 1'b0;

        // ------------------------------------------------------------------
        // 1. Reset behavior: rst_n=0 keeps led===0 even when activity toggles
        // ------------------------------------------------------------------
        #1;
        if (led !== 1'b0) fail_msg("rst_n=0 initial led must be 0");

        @(posedge clk);
        activity = 1'b1;
        repeat (4) @(posedge clk);
        #1;
        if (led !== 1'b0) fail_msg("rst_n=0 must keep led===0 while activity=1");

        @(negedge clk);
        activity = 1'b0;
        repeat (2) @(posedge clk);
        @(negedge clk);
        rst_n = 1'b1;
        repeat (4) @(posedge clk);
        #1;
        if (led !== 1'b0) fail_msg("post-reset idle led must stay 0");
        $display("SCENARIO_RESET_PASS");

        // ------------------------------------------------------------------
        // 2. 2-FF sync latency + exact 20-cycle stretch duration
        // ------------------------------------------------------------------
        // Launch pulse at T0 (+3ns after posedge clk, held for 1 full period)
        @(posedge clk);
        #3;
        activity = 1'b1;
        #CLK_PERIOD;
        activity = 1'b0;

        // At T0+1 (1st posedge after rise), 2-FF sync has only stage-1 captured: led MUST be 0
        @(posedge clk);
        #1;
        if (led !== 1'b0) fail_msg("2-FF sync violation: led asserted within 1 clock");

        // Wait up to 3 clocks for synchronized rising edge to assert led
        cyc = 0;
        while (led !== 1'b1 && cyc < 4) begin
            @(posedge clk);
            #1;
            cyc = cyc + 1;
        end
        if (led !== 1'b1) fail_msg("led failed to assert after 2-FF sync latency");

        // Count exact cycles led stays 1
        high_cycles = 1;
        for (cyc = 2; cyc <= EXPECTED_CYC; cyc = cyc + 1) begin
            @(posedge clk);
            #1;
            if (led !== 1'b1) fail_msg("led dropped early before STRETCH_MS cycles elapsed");
            high_cycles = high_cycles + 1;
        end
        if (high_cycles !== EXPECTED_CYC) fail_msg("exact stretch cycle count mismatch");

        @(posedge clk);
        #1;
        if (led !== 1'b0) fail_msg("led did not drop to 0 after exact stretch duration");
        $display("SCENARIO_EXACT_DURATION_PASS");

        // ------------------------------------------------------------------
        // 3. Rising-edge-only: holding activity=1 does NOT re-trigger
        // ------------------------------------------------------------------
        @(posedge clk);
        #3;
        activity = 1'b1;

        cyc = 0;
        while (led !== 1'b1 && cyc < 5) begin
            @(posedge clk);
            #1;
            cyc = cyc + 1;
        end
        if (led !== 1'b1) fail_msg("sustained activity=1 failed initial trigger");

        for (cyc = 2; cyc <= EXPECTED_CYC; cyc = cyc + 1) begin
            @(posedge clk);
            #1;
            if (led !== 1'b1) fail_msg("sustained activity=1 dropped early");
        end

        // Next 25 cycles with activity still 1 must keep led === 0
        for (cyc = 0; cyc < 25; cyc = cyc + 1) begin
            @(posedge clk);
            #1;
            if (led !== 1'b0) fail_msg("sustained activity=1 re-triggered without new rising edge");
        end

        // Falling edge 1->0 must not trigger
        @(negedge clk);
        activity = 1'b0;
        for (cyc = 0; cyc < 6; cyc = cyc + 1) begin
            @(posedge clk);
            #1;
            if (led !== 1'b0) fail_msg("falling edge 1->0 must not trigger led");
        end
        $display("SCENARIO_SYNC_EDGE_PASS");

        // ------------------------------------------------------------------
        // 4. Mid-stretch re-trigger extends cleanly without glitching low
        // ------------------------------------------------------------------
        // T0: pulse 1
        @(posedge clk);
        #3;
        activity = 1'b1;
        #CLK_PERIOD;
        activity = 1'b0;

        // T0+1..T0+9 (total 10 edges from T0)
        repeat (9) @(posedge clk);
        // T0+10: pulse 2 (10 clocks after pulse 1)
        #3;
        activity = 1'b1;
        #CLK_PERIOD;
        activity = 1'b0;

        // Wait for initial led==1 if not already sampled (at T0+3 it went high)
        // Re-align cleanly by checking from a fresh pulse sequence:
        // Wait until idle first, then run deterministic T0 / T0+10 count from T0.
        repeat (EXPECTED_CYC + 5) @(posedge clk);
        #1;
        if (led !== 1'b0) fail_msg("pre-retrigger settle failed");

        // Deterministic T0 -> T0+10 retrigger measurement:
        @(posedge clk); // T0
        #3;
        activity = 1'b1;
        #CLK_PERIOD;    // passes T0+1
        activity = 1'b0;

        @(posedge clk); // T0+2 (act_s1=1, act_rise=1)
        @(posedge clk); // T0+3 (cycle 1 of led==1)
        #1;
        if (led !== 1'b1) fail_msg("retrigger test: led not 1 at T0+3");

        glitch_low = 1'b0;
        high_cycles = 1;
        // Count cycles 2..7 (T0+4..T0+9)
        for (cyc = 2; cyc <= 7; cyc = cyc + 1) begin
            @(posedge clk);
            #1;
            if (led !== 1'b1) glitch_low = 1'b1;
            high_cycles = high_cycles + 1;
        end
        // T0+10 (cycle 8 of led==1): fire pulse 2
        @(posedge clk);
        #3;
        activity = 1'b1;
        if (led !== 1'b1) glitch_low = 1'b1;
        high_cycles = high_cycles + 1;
        #CLK_PERIOD;    // passes T0+11
        activity = 1'b0;

        // Check T0+11 itself was still 1
        #1;
        if (led !== 1'b1) glitch_low = 1'b1;
        high_cycles = high_cycles + 1;

        // Count remaining cycles until T0+32 (expected total = 10 + 20 = 30 cycles)
        for (cyc = 10; cyc <= 30; cyc = cyc + 1) begin
            @(posedge clk);
            #1;
            if (led !== 1'b1) glitch_low = 1'b1;
            high_cycles = high_cycles + 1;
        end

        if (glitch_low !== 1'b0) fail_msg("mid-stretch retrigger glitched led low");
        if (high_cycles !== 30) fail_msg("mid-stretch retrigger total high cycles != 30");

        @(posedge clk); // T0+33
        #1;
        if (led !== 1'b0) fail_msg("mid-stretch retrigger failed to drop on cycle 31");
        $display("SCENARIO_RETRIGGER_PASS");

        // ------------------------------------------------------------------
        // 5. Mid-stretch rst_n=0 immediately clears led and counter
        // ------------------------------------------------------------------
        @(posedge clk);
        #3;
        activity = 1'b1;
        #CLK_PERIOD;
        activity = 1'b0;

        cyc = 0;
        while (led !== 1'b1 && cyc < 5) begin
            @(posedge clk);
            #1;
            cyc = cyc + 1;
        end
        if (led !== 1'b1) fail_msg("mid-reset test: led failed to go high");

        repeat (3) @(posedge clk);
        #3;
        rst_n = 1'b0;
        #1;
        if (led !== 1'b0) fail_msg("mid-stretch rst_n=0 did not immediately clear led");

        @(negedge clk);
        rst_n = 1'b1;
        for (cyc = 0; cyc < 6; cyc = cyc + 1) begin
            @(posedge clk);
            #1;
            if (led !== 1'b0) fail_msg("post mid-stretch reset led resumed unexpectedly");
        end
        $display("SCENARIO_MID_RESET_PASS");

        $display("PASS: tb_e2e_activity_stretcher all scenarios passed");
        $finish;
    end
endmodule
