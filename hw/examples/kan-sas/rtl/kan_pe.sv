package pe_shape;
    localparam int unsigned A_WORD         = 0;
    localparam int unsigned PACK_SHIFT     = 0;
    localparam int unsigned BC_BITS        = 0;
    localparam int unsigned P_WORD         = 48;
    localparam int unsigned LATENCY        = 3 + nm_shape::N;
    localparam int unsigned ROW_SKEW       = nm_shape::N + (nm_shape::PE_CASCADE ? 0 : 1);
    localparam int unsigned ACC_STAGES     = 1;
    localparam bit          ACC_OWN        = 1'b0;
    localparam bit          SUM_FLOAT      = 1'b0;
    localparam int unsigned ENCODE_BITS    = encode_shape::BITS;
    localparam int unsigned ENCODE_LATENCY = encode_shape::LATENCY;
endpackage : pe_shape

module pe #(
    parameter bit           USE_BCIN  = 1'b0,
    parameter bit           USE_PCIN  = 1'b1,
    parameter int unsigned  N_W       = 1,
    parameter int unsigned  N_A       = 1,
    parameter int unsigned  A_BITS    = 44,
    parameter int unsigned  B_BITS    = 64,
    parameter int unsigned  BC_BITS   = B_BITS,
    parameter int unsigned  P_BITS    = 48,
    parameter int unsigned  PROD_BITS = 16
) (
    input  logic                clk,

    input  logic [A_BITS-1:0]   a_in,
    input  logic [B_BITS-1:0]   b_in,
    input  logic                b_load,
    input  logic                b_update,
    input  logic [BC_BITS-1:0]  bcin,
    input  logic [47:0]         pcin,

    output logic [A_BITS-1:0]   a_out,
    output logic                b_load_out,
    output logic                b_update_out,
    output logic [BC_BITS-1:0]  bcout,
    output logic [47:0]         p,
    output logic [47:0]         pcout
);
    localparam string       ARITH_KIND   = "nm";
    localparam int unsigned ARITH_N      = nm_shape::N;
    localparam int unsigned ARITH_M      = nm_shape::M;
    localparam bit          ARITH_FIXED  = nm_shape::FIXED;
    localparam int unsigned ARITH_W_BITS = 8;
    localparam int unsigned ARITH_A_BITS = 8;

    logic [A_BITS-1:0]        a_q;
    logic                     b_load_q;
    logic                     b_update_q;
    logic [B_BITS-1:0]        shadow_q;
    logic [B_BITS-1:0]        transit_q;
    logic [8*nm_shape::M-1:0] active_q;

    always_ff @(posedge clk) begin
        a_q        <= a_in;
        b_load_q   <= b_load;
        b_update_q <= b_update;
        if (b_load) begin
            shadow_q  <= USE_BCIN ? bcin[B_BITS-1:0] : b_in;
            transit_q <= shadow_q;
        end
        if (b_update) active_q <= shadow_q[8*nm_shape::M-1:0];
    end

    assign a_out        = a_q;
    assign b_load_out   = b_load_q;
    assign b_update_out = b_update_q;
    assign bcout        = BC_BITS'(transit_q);

    nm_pe #(
        .N       (nm_shape::N),
        .M       (nm_shape::M),
        .FIXED   (nm_shape::FIXED),
        .CASCADE (nm_shape::PE_CASCADE),
        .SUM_IN  (USE_PCIN)
    ) u_nm (
        .clk,
        .pairs   (a_q[encode_shape::BITS-1:0]),
        .weights (active_q),
        .sum_in  (pcin),
        .sum     (p),
        .sum_out (pcout)
    );
endmodule : pe
