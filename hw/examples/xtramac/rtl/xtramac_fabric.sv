// XtraMAC's design a as the fabric PE's multiplier and accumulate.

package mul_shape;
    localparam int unsigned LATENCY = xtramac_format::MUL_LAT + xtramac_format::MID_STAGES;
endpackage : mul_shape

package add_shape;
    localparam int unsigned STAGES  = xtramac_format::ADD_LAT;
    localparam bit          FLOAT   = 1'b1;
    localparam logic [15:0] ZERO    = 16'h0000;
    localparam bit          ACC_OWN = xtramac_format::ACC_OWN;
endpackage : add_shape

module mul_impl
    import xtramac_format::*;
(
    input  logic               clk,
    input  logic [17:0]        w     [2],
    input  logic [15:0]        a     [1],
    output logic signed [15:0] ones  [2][1],
    output logic               carry [2][1]
);
  localparam string ARITH_FORMAT            = "xtramac_a6c";
  localparam string ARITH_PRODUCT_UNDERFLOW = "inf";
  localparam string ARITH_MODES_0           = "bf16";
  localparam string ARITH_MODES_1           = "int4";

  function automatic [15:0] int4_to_bf16;
    input [3:0] x;
    reg [7:0]  val8, mag, shift_tmp;
    reg        sign;
    reg [7:0]  exp_bf16;
    reg [6:0]  frac_bf16;
    integer    k;
    begin
      val8 = {{4{x[3]}}, x};
      sign = val8[7];
      mag  = sign ? (~val8 + 8'd1) : val8;
      if (mag == 8'd0) begin
        int4_to_bf16 = {sign, 15'd0};
      end else begin
        casex (mag)
          8'b1xxxxxxx: k = 7;
          8'b01xxxxxx: k = 6;
          8'b001xxxxx: k = 5;
          8'b0001xxxx: k = 4;
          8'b00001xxx: k = 3;
          8'b000001xx: k = 2;
          8'b0000001x: k = 1;
          default:     k = 0;
        endcase
        exp_bf16  = k + 8'd127;
        shift_tmp = mag << (7 - k);
        frac_bf16 = shift_tmp[6:0];
        int4_to_bf16 = {sign, exp_bf16, frac_bf16};
      end
    end
  endfunction

    logic [31:0] a32, p32;
    logic [31:0] mid [MID_STAGES+1];
    for (genvar col = 0; col < 2; col++) begin : gen_col
        assign a32[col*16 +: 16] = INT4_ONLY || w[col][16] ? int4_to_bf16(w[col][3:0]) : w[col][15:0];
    end
    bf16_mul_2lane #(
        .LATENCY(MUL_LAT)
    ) u_mul (
        .clk,
        .a32,
        .b16 (a[0]),
        .p32
    );
    assign mid[0] = p32;
    for (genvar s = 0; s < MID_STAGES; s++) begin : gen_mid
        always_ff @(posedge clk) mid[s+1] <= mid[s];
    end
    assign ones  = '{'{mid[MID_STAGES][15:0]}, '{mid[MID_STAGES][31:16]}};
    assign carry = '{default: 1'b0};
endmodule : mul_impl

module add_impl #(
    parameter int unsigned P_BITS    = 16,
    parameter int unsigned PROD_BITS = 16
) (
    input  logic              clk,
    input  logic [P_BITS-1:0] psum_in,
    input  logic [15:0]       ones,
    input  logic              carry,
    output logic [P_BITS-1:0] psum
);
    bf16_add #(
        .LATENCY(xtramac_format::ADD_LAT)
    ) u_add (
        .clk,
        .a16 (ones),
        .b16 (psum_in),
        .c16 (psum)
    );
    initial assert (P_BITS == 16);
endmodule : add_impl

module sum_impl #(
    parameter int unsigned P_BITS = 16
) (
    input  logic [P_BITS-1:0] sum,
    output logic [15:0]       value
);
    assign value = sum;
endmodule : sum_impl
